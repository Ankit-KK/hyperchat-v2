// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { canonicalJson, challengeOf, sha256Hex } from "../lib/canonical";

/** Shadow payout batches with only the network mocked: the real client, guard and approval panel run. */
type Answer = { status: number; body: unknown; text?: string };
const requests: { method: string; path: string; body: unknown }[] = [];
const signals: boolean[] = []; // whether each request carried an abort signal (the manifest download's timeout)
const grants: (string | null)[] = []; // the step-up grant each POST carried
let routes: Record<string, (body: unknown, grant: string | null) => Answer | Promise<Answer>>;
const answer = (body: unknown, status = 200): Answer => ({ status, body });
vi.stubGlobal("fetch", async (input: string | URL, init?: RequestInit) => {
  const url = new URL(String(input));
  const method = init?.method ?? "GET";
  signals.push(init?.signal instanceof AbortSignal);
  requests.push({
    method,
    path: url.pathname + url.search,
    body: init?.body ? JSON.parse(String(init.body)) : undefined,
  });
  const grant = new Headers(init?.headers).get("x-step-up-grant");
  if (method === "POST" && url.pathname.includes("/payouts/")) grants.push(grant);
  const route = routes[`${method} ${url.pathname}`];
  const a = route ? await route(requests.at(-1)!.body, grant) : answer({ error: "no route" }, 404);
  return a.text !== undefined
    ? new Response(a.text, { status: a.status, headers: { "content-type": "text/csv" } })
    : new Response(JSON.stringify(a.body), {
        status: a.status,
        headers: { "content-type": "application/json" },
      });
});
const { PayoutBatches } = await import("./payouts");

const draft = { admin: "u1", enforcement: "draft", recheck: vi.fn() };
const active = { admin: "u1", enforcement: "active", recheck: vi.fn() };
const DIGEST = "ab".repeat(32);
const batch = (over: object = {}) => ({
  id: 7,
  as_of: "2026-12-08T00:00:00Z",
  mode: "shadow",
  line_count: 2,
  total_inr_paise: 1250050,
  excluded_count: 1,
  line_digest: DIGEST,
  built_at: "2026-12-08T01:00:00Z",
  approvals: 0,
  closed_as: null,
  manifest_sha256: null,
  ...over,
});
const lines = [
  {
    instruction_id: "i1",
    streamer_id: "s1",
    amount_inr_paise: 1000000,
    account_last4: "6789",
    excluded_reason: null,
  },
  {
    instruction_id: "i2",
    streamer_id: "s2",
    amount_inr_paise: 250050,
    account_last4: null,
    excluded_reason: "payout_block",
  },
];
const detail =
  (b = batch()) =>
  () =>
    answer({
      mode: "shadow",
      batch: b,
      lines,
      events: [{ event: "built", actor_user_id: null, reason: null, recorded_at: "2026-12-08T01:00:00Z" }],
    });
const stepUp = (action: string, target: string, params: object) => () =>
  answer(
    {
      error: "Approve this action with your passkey",
      code: null,
      reason: "step_up_required",
      step_up: { action, target, params },
    },
    403,
  );
const posts = () => requests.filter((r) => r.method === "POST" && r.path.includes("/payouts/"));
const show = (b: ReturnType<typeof batch>, events: object[] = []) => {
  routes["GET /api/v1/admin/payouts/batches"] = () => answer({ mode: "shadow", batches: [b] });
  routes["GET /api/v1/admin/payouts/batches/7"] = () => answer({ mode: "shadow", batch: b, lines, events });
};
const APPROVE = "Approve this batch (shadow, pays nothing)…";
const BUILD = "Build the shadow manifest…";
const REJECT = "Reject the batch…";
const offered = () =>
  [APPROVE, BUILD, REJECT].filter((name) => screen.queryByRole("button", { name }) !== null);
const approvedBy = (id: string) => ({
  event: "approved",
  actor_user_id: id,
  reason: null,
  recorded_at: "2026-12-08T02:00:00Z",
});

/** The verifier's side of a passkey ceremony for `u1` on this page's own host, and a passkey that always answers. */
const buf = (n: number) => new Uint8Array([n]).buffer;
const credentials = {
  get: vi.fn(async () => ({
    id: "cred",
    rawId: buf(7),
    type: "public-key",
    response: { clientDataJSON: buf(1), authenticatorData: buf(2), signature: buf(3), userHandle: null },
    getClientExtensionResults: () => ({}),
  })),
} as unknown as CredentialsContainer;
function passkeyWorks() {
  let asked: { action: string; target: string; params: object };
  routes["POST /api/v1/auth/mfa/assertion/options"] = async (body) => {
    asked = body as typeof asked;
    const now = Math.floor(Date.now() / 1000);
    const canonical = canonicalJson({
      v: 1,
      purpose: "action",
      rp_id: window.location.hostname,
      admin: "u1",
      session: "a".repeat(64),
      ...asked,
      params_hash: await sha256Hex(canonicalJson(asked.params)),
      nonce: "n",
      issued_at: now,
      expires_at: now + 180,
    });
    const challenge = await challengeOf(canonical);
    const public_key = { rpId: window.location.hostname, challenge, allowCredentials: [] };
    return answer({ challenge_id: "c1", canonical, public_key });
  };
  routes["POST /api/v1/auth/mfa/assertion/verify"] = async () =>
    answer({
      grant_id: "g1",
      action: asked.action,
      target: asked.target,
      params_hash: await sha256Hex(canonicalJson(asked.params)),
    });
}
/** A payout action as the API answers it: a passkey is asked for first, and `then` only after it. */
function afterPasskey(step: "approve" | "reject" | "manifest", action: string, params: object, then: Answer) {
  passkeyWorks();
  routes[`POST /api/v1/admin/payouts/batches/7/${step}`] = (_b, grant) =>
    grant === "g1" ? then : stepUp(action, "payout-batch:7", params)();
}
async function press(name: string) {
  await act(async () => void fireEvent.click(screen.getByRole("button", { name })));
  await act(
    async () => void fireEvent.click(await screen.findByRole("button", { name: "Approve with passkey" })),
  );
}
const withKey = { ...draft, credentials };

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-08T03:00:00Z") }); // within the batch's window
  requests.length = 0;
  grants.length = 0;
  routes = {
    "GET /api/v1/admin/payouts/batches": () => answer({ mode: "shadow", batches: [batch()] }),
    "GET /api/v1/admin/payouts/batches/7": detail(),
  };
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

async function openBatch(ctx = draft) {
  render(<PayoutBatches ctx={ctx} />);
  fireEvent.click(await screen.findByRole("button", { name: "Open batch 7" }));
  return screen.findByRole("region", { name: "Batch 7" });
}

describe("shadow payout batches", () => {
  it("says plainly that nothing is paid, lists the batch and shows its lines", async () => {
    await openBatch();
    expect(
      screen.getByText(/Nothing here pays anyone: no money moves, no instruction is sent to a bank/),
    ).toBeTruthy();
    expect(
      screen.getAllByText(/open: waiting for the owner's approval \(shadow, not paid\)/).length,
    ).toBeGreaterThan(0);
    expect(screen.getAllByText(/12500.50 INR/).length).toBeGreaterThan(0);
    expect(screen.getByText("ending 6789")).toBeTruthy();
    expect(screen.getByText("a payout block is in force for the creator")).toBeTruthy();
    expect(screen.getByText(`Digest of the lines: ${DIGEST}`)).toBeTruthy();
    for (const b of screen.getAllByRole("button"))
      expect(b.textContent).not.toMatch(/\bpay (now|out)\b|send (the )?(money|payout)/i);
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it.each([
    [
      "approve",
      "Approve this batch (shadow, pays nothing)…",
      "payout.batch.approve",
      { digest: DIGEST },
      "approve",
    ],
    ["manifest", "Build the shadow manifest…", "payout.manifest.export", {}, "manifest"],
  ])(
    "asks for a passkey for %s, even while enforcement is draft, naming exactly that action",
    async (_n, button, action, params, path) => {
      if (path === "manifest") show(batch({ approvals: 1 }), [approvedBy("owner")]);
      routes[`POST /api/v1/admin/payouts/batches/7/${path}`] = stepUp(action, "payout-batch:7", params);
      await openBatch(draft);
      await act(async () => void fireEvent.click(screen.getByRole("button", { name: button })));
      expect(await screen.findByRole("button", { name: "Approve with passkey" })).toBeTruthy();
      expect(screen.getAllByText(/pays? nothing|Nothing is paid|nothing is paid/i).length).toBeGreaterThan(0);
      await act(async () => void fireEvent.click(screen.getByRole("button", { name: "Cancel" })));
      expect(await screen.findByText("The action was not approved.")).toBeTruthy();
      expect(posts()).toHaveLength(1); // only the first request, which carried no grant
      expect(posts()[0]!.body).toEqual(path === "approve" ? { digest: DIGEST } : undefined); // the digest reviewed
    },
  );

  it("refuses to approve an action the API did not name (a different one)", async () => {
    routes["POST /api/v1/admin/payouts/batches/7/approve"] = stepUp("payout.batch.reject", "payout-batch:7", {
      reason: "x",
    });
    await openBatch(active);
    await act(
      async () =>
        void fireEvent.click(
          screen.getByRole("button", { name: "Approve this batch (shadow, pays nothing)…" }),
        ),
    );
    expect(
      await screen.findByText(/asked to approve a different action, so nothing was approved or sent/),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Approve with passkey" })).toBeNull();
  });

  it("rejects only with a reason of 10 to 500 characters, trimmed as the API trims it", async () => {
    routes["POST /api/v1/admin/payouts/batches/7/reject"] = stepUp("payout.batch.reject", "payout-batch:7", {
      reason: "Balance fell after the build",
    });
    await openBatch();
    fireEvent.change(screen.getByLabelText("Reason for rejecting (10 to 500 characters)"), {
      target: { value: "too short" },
    });
    await act(async () => void fireEvent.click(screen.getByRole("button", { name: "Reject the batch…" })));
    expect(screen.getByRole("alert").textContent).toBe("Give the reason in 10 to 500 characters.");
    expect(posts()).toEqual([]);
    fireEvent.change(screen.getByLabelText("Reason for rejecting (10 to 500 characters)"), {
      target: { value: "  Balance fell after the build " },
    });
    await act(async () => void fireEvent.click(screen.getByRole("button", { name: "Reject the batch…" })));
    expect(posts()[0]!.body).toEqual({ reason: "Balance fell after the build" });
    expect(await screen.findByRole("button", { name: "Approve with passkey" })).toBeTruthy();
    expect(screen.getByText(/Nothing is paid either way/)).toBeTruthy();
  });

  it("says so when the list is cut at the API's 100 newest, and not otherwise", async () => {
    render(<PayoutBatches ctx={draft} />);
    await screen.findByRole("button", { name: "Open batch 7" });
    expect(screen.queryByText(/Showing the newest 100 batches/)).toBeNull();
    cleanup();
    routes["GET /api/v1/admin/payouts/batches"] = () =>
      answer({ mode: "shadow", batches: Array.from({ length: 100 }, (_, i) => batch({ id: i + 1 })) });
    render(<PayoutBatches ctx={draft} />);
    expect(await screen.findByText(/Showing the newest 100 batches/)).toBeTruthy();
  });

  it("tells every administrator, before any passkey step, what only the owner's recorded account may do", async () => {
    await openBatch();
    expect(
      screen.getByText(/Only the platform owner's recorded account can approve or reject a batch/),
    ).toBeTruthy();
    expect(screen.getByText(/refused, and only after the passkey step/)).toBeTruthy();
    // the database asks for the owner's approval of the manifest's batch, not for the owner to build it
    expect(screen.getByText(/any administrator can build its shadow manifest/)).toBeTruthy();
  });

  it.each([
    ["open", batch(), [], [APPROVE, REJECT], /open: waiting for the owner's approval/],
    [
      "approved by another account",
      batch({ approvals: 1 }),
      [approvedBy("owner")],
      [APPROVE, BUILD, REJECT],
      /approved by 1 \(shadow\), not paid/,
    ],
    [
      "approved by this account",
      batch({ approvals: 1 }),
      [approvedBy("u1")],
      [BUILD, REJECT],
      /approved by 1 \(shadow\), not paid/,
    ],
    [
      "manifested",
      batch({ approvals: 1, closed_as: "manifested", manifest_sha256: "c".repeat(64) }),
      [approvedBy("u1")],
      [REJECT],
      /the owner can still reject it/,
    ],
    [
      "exported",
      batch({ approvals: 1, closed_as: "exported", manifest_sha256: "c".repeat(64) }),
      [approvedBy("u1")],
      [],
      /closed: exported as a file, final \(nothing paid\)/,
    ],
    ["expired", batch({ closed_as: "expired" }), [], [], /closed: expired \(nothing paid\)/],
    [
      "rejected after its manifest",
      batch({ approvals: 1, closed_as: "rejected", manifest_sha256: "c".repeat(64) }),
      [approvedBy("u1")],
      [],
      /closed: rejected \(nothing paid\)/,
    ],
    [
      "in a state this page does not know",
      batch({ closed_as: "withdrawn" }),
      [],
      [],
      /closed: withdrawn \(a state this page does not know\)/,
    ],
  ])("offers only what a batch still allows when it is %s", async (_n, b, events, buttons, words) => {
    show(b, events);
    await openBatch();
    expect(screen.getAllByText(words).length).toBeGreaterThan(0);
    expect(offered()).toEqual(buttons);
    for (const el of screen.getAllByRole("button"))
      expect(el.textContent).not.toMatch(/export|\bpay (now|out)\b|send (the )?(money|payout)/i);
  });

  const manifestedAt = (recorded_at: string) => ({
    event: "manifested",
    actor_user_id: "u1",
    reason: null,
    recorded_at,
  });
  const manifested = batch({ approvals: 1, closed_as: "manifested", manifest_sha256: "c".repeat(64) });

  it.each([
    ["open", batch(), [], "approval", [APPROVE, REJECT]],
    ["approved", batch({ approvals: 1 }), [approvedBy("owner")], "approval", [APPROVE, BUILD, REJECT]],
    ["manifested", manifested, [manifestedAt("2026-12-08T01:00:00Z")], "export", [REJECT]],
  ])(
    "warns after three days that a batch still %s is probably past its window",
    async (_n, b, events, kind, before) => {
      show(b, events);
      vi.setSystemTime(new Date("2026-12-11T01:00:00Z")); // exactly three days: not past it yet
      await openBatch();
      expect(screen.queryByText(/probably past its/)).toBeNull();
      expect(offered()).toEqual(before);
      cleanup();
      vi.setSystemTime(new Date("2026-12-11T01:00:01Z"));
      const region = await openBatch();
      const text = within(region).getByText(new RegExp(`probably past its ${kind} window`)).textContent!;
      expect(text).toMatch(
        /an estimate from that time and this computer's clock, not the database's recorded state/,
      );
      expect(text).toMatch(/can be shorter than 3 days, never longer/);
      expect(text).toMatch(/The database decides/);
      expect(text).toMatch(
        /next payout run records the expiry, unless every provider's payout gate is closed/,
      );
      expect(document.body.textContent).not.toMatch(/\bexpired\b/i); // that word is the recorded state
      expect(offered()).toEqual([REJECT]);
    },
  );

  it("counts a manifested batch's window from its manifest, not from its build", async () => {
    show(manifested, [manifestedAt("2026-12-10T01:00:00Z")]);
    vi.setSystemTime(new Date("2026-12-12T01:00:00Z"));
    await openBatch();
    expect(screen.queryByText(/probably past its/)).toBeNull();
  });

  it("marks the estimate in the list too, where the build time is enough to make it", async () => {
    vi.setSystemTime(new Date("2026-12-12T01:00:00Z"));
    render(<PayoutBatches ctx={draft} />);
    expect(await screen.findByText(/probably past its approval window \(estimate\)/)).toBeTruthy();
  });

  it.each(["rejected", "expired", "exported"])(
    "does not estimate for a batch recorded as %s",
    async (closed_as) => {
      show(batch({ closed_as }), []);
      vi.setSystemTime(new Date("2026-12-20T01:00:00Z"));
      await openBatch();
      expect(screen.queryByText(/probably past its/)).toBeNull();
    },
  );

  /** The answers of migration 0141 (draft #463): the database's window and approver, and no account id anywhere. */
  describe("with the database's own window and approver (0141)", () => {
    const ENDS = "2026-12-11T01:00:00.123456+00:00";
    const windowed = (over: object = {}) =>
      batch({ window_ends_at: ENDS, window_has_passed: false, ...over });
    const did = (event: string, actor: string | null) => ({
      event,
      actor,
      reason: null,
      recorded_at: "2026-12-08T02:00:00Z",
    });
    const me = { approver_recorded: true, you_are_approver: true };
    const other = { approver_recorded: true, you_are_approver: false };
    const nobody = { approver_recorded: false, you_are_approver: false };
    const showNew = (b: ReturnType<typeof batch>, events: object[] = [], approver: object = me) => {
      routes["GET /api/v1/admin/payouts/batches"] = () =>
        answer({ mode: "shadow", ...approver, batches: [b] });
      routes["GET /api/v1/admin/payouts/batches/7"] = () =>
        answer({ mode: "shadow", ...approver, batch: b, lines, events });
    };

    it.each([
      ["open, for the approver", windowed(), [], me, [APPROVE, REJECT]],
      ["approved by you", windowed({ approvals: 1 }), [did("approved", "you")], me, [BUILD, REJECT]],
      [
        "approved by an earlier approver, for the approver now",
        windowed({ approvals: 1 }),
        [did("approved", "another administrator")],
        me,
        [APPROVE, BUILD, REJECT],
      ],
      ["another step by you, not an approval", windowed(), [did("noted", "you")], me, [APPROVE, REJECT]],
      ["open, for another administrator", windowed(), [], other, []],
      [
        "approved, for another administrator",
        windowed({ approvals: 1 }),
        [did("approved", "another administrator")],
        other,
        [BUILD],
      ],
      ["open, with no approver recorded", windowed(), [], nobody, []],
    ])("offers only what the database allows this account: %s", async (_n, b, events, approver, buttons) => {
      showNew(b, events, approver);
      await openBatch();
      expect(offered()).toEqual(buttons);
    });

    it("says why Approve and Reject are missing, and that the database decides", async () => {
      showNew(windowed(), [], other);
      await openBatch();
      expect(
        screen.getByText(/not the recorded approver.*not offered here.*The database decides in any case/),
      ).toBeTruthy();
      cleanup();
      showNew(windowed(), [], nobody);
      await openBatch();
      expect(screen.getByText(/No approver is recorded now.*The database decides in any case/)).toBeTruthy();
      cleanup();
      showNew(windowed(), [], me);
      await openBatch();
      expect(screen.queryByText(/not offered here/)).toBeNull();
      cleanup();
      showNew(batch({ closed_as: "rejected", window_ends_at: null, window_has_passed: null }), [], other);
      await openBatch();
      expect(screen.queryByText(/not offered here/)).toBeNull(); // nothing is left to approve or reject
    });

    it("takes the window from the database, never from this computer's clock", async () => {
      showNew(windowed());
      vi.setSystemTime(new Date("2027-01-20T01:00:00Z")); // a clock weeks ahead
      const region = await openBatch();
      expect(screen.queryByText(/window has passed|probably past/)).toBeNull();
      expect(offered()).toEqual([APPROVE, REJECT]);
      expect(within(region).getByText(/The approval window ends .*11 Dec 2026/)).toBeTruthy();
    });

    it.each([
      ["approval", windowed({ window_has_passed: true }), []],
      ["export", windowed({ approvals: 1, closed_as: "manifested", window_has_passed: true }), []],
    ])("tells a passed %s window apart from a batch recorded as expired", async (kind, b, events) => {
      showNew(b, events); // within three days by this clock: a shorter rule has passed
      const region = await openBatch();
      const text = within(region).getByText(
        new RegExp(`The ${kind} window of this batch has passed`),
      ).textContent!;
      expect(text).toMatch(/11 Dec 2026/);
      expect(text).toMatch(/by the database's clock/);
      expect(text).toMatch(/not recorded as expired/);
      expect(text).toMatch(/information only/);
      expect(text).toMatch(/checks the window again itself, and refuses to/);
      expect(text).not.toMatch(/estimate|this computer/);
      expect(screen.getByText(new RegExp(`${kind} window has passed, not recorded as expired`))).toBeTruthy();
      expect(screen.queryByText(/closed: expired/)).toBeNull();
      expect(offered()).toEqual([REJECT]);
    });

    it("says nothing about a window once the batch is recorded as expired", async () => {
      showNew(batch({ closed_as: "expired", window_ends_at: null, window_has_passed: null }));
      vi.setSystemTime(new Date("2026-12-20T01:00:00Z"));
      await openBatch();
      expect(screen.getAllByText(/closed: expired \(nothing paid\)/).length).toBeGreaterThan(0);
      expect(screen.queryByText(/window (of|ends|has)|probably past/)).toBeNull();
    });

    it("makes no estimate of its own when the database gives no window", async () => {
      showNew(windowed({ window_ends_at: null, window_has_passed: null })); // ended between the API's two reads
      vi.setSystemTime(new Date("2026-12-20T01:00:00Z"));
      await openBatch();
      expect(screen.queryByText(/window (of|ends|has)|probably past/)).toBeNull();
    });

    it("shows who acted only as the API words it, and does not claim anonymity", async () => {
      showNew(windowed({ approvals: 1 }), [
        did("approved", "another administrator"),
        did("manifested", "you"),
        did("expired", null),
      ]);
      const region = await openBatch();
      const rows = within(region)
        .getAllByRole("listitem", { hidden: true })
        .map((li) => li.textContent);
      expect(rows[0]).toMatch(/approved by another administrator$/);
      expect(rows[1]).toMatch(/manifested by you$/);
      expect(rows[2]).toMatch(/expired$/);
      expect(within(region).getByText(/With only two administrators.*the other one/)).toBeTruthy();
      const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
      expect(violations).toEqual([]);
    });
  });

  it("never shows the account id an older API still returns", async () => {
    show(batch({ approvals: 1 }), [approvedBy("owner-account-id")]);
    const region = await openBatch();
    expect(region.textContent).not.toMatch(/owner-account-id|another administrator/);
  });

  it("rejects a manifested batch with the passkey and one grant", async () => {
    show(batch({ approvals: 1, closed_as: "manifested", manifest_sha256: "c".repeat(64) }), [
      approvedBy("u1"),
    ]);
    const reason = "The bank details look wrong";
    const done = answer({ id: 7, mode: "shadow", result: "rejected", voided: 2 });
    afterPasskey("reject", "payout.batch.reject", { reason }, done);
    await openBatch(withKey);
    fireEvent.change(screen.getByLabelText("Reason for rejecting (10 to 500 characters)"), {
      target: { value: reason },
    });
    await press(REJECT);
    expect(
      await screen.findByText(/Batch 7 rejected: 2 instructions voided. Nothing was paid./),
    ).toBeTruthy();
    expect(grants).toEqual([null, "g1"]);
  });

  it.each([
    ["approve", APPROVE, "payout.batch.approve", { digest: DIGEST }],
    ["reject", REJECT, "payout.batch.reject", { reason: "The bank details look wrong" }],
  ] as const)(
    "shows an administrator who is not the owner that %s was refused",
    async (step, name, action, params) => {
      const error = "Only the recorded owner account approves, rejects or exports payout batches";
      afterPasskey(step, action, params, answer({ error, code: "not_owner" }, 403));
      await openBatch(withKey);
      fireEvent.change(screen.getByLabelText("Reason for rejecting (10 to 500 characters)"), {
        target: { value: "The bank details look wrong" },
      });
      await press(name);
      expect(await screen.findByText(error)).toBeTruthy();
      expect(screen.queryByText(/Approved in shadow|instructions voided/)).toBeNull();
      expect(grants).toEqual([null, "g1"]); // the passkey was used once and nothing was sent again
    },
  );

  it.each([
    [409, "payout_block", /A payment block is in force for a creator in this batch/],
    [
      409,
      "payout_gate_closed",
      /The payout gate is closed for every provider, or for one that a creator in this batch was paid through/,
    ],
    [409, "balance_changed", /A creator's balance fell after this batch was built/],
    [409, "blocks_present", /A creator in this batch is blocked or on hold/],
    [409, "account_changed", /A creator's payout account changed after this batch was built/],
    [503, "busy", /Another payout action or a payment update is in progress/],
  ])("words the %s %s refusal plainly and says that nothing was recorded", async (status, code, words) => {
    afterPasskey(
      "approve",
      "payout.batch.approve",
      { digest: DIGEST },
      answer({ error: "the API's sentence", code }, status),
    );
    await openBatch(withKey);
    await press(APPROVE);
    const note = await screen.findByText(words);
    expect(note.textContent).toMatch(/Nothing was recorded and nothing was paid/);
    expect(note.textContent).not.toMatch(/may have gone through|walk/);
  });

  it("keeps an unclear answer unclear: a server error may have gone through", async () => {
    afterPasskey("approve", "payout.batch.approve", { digest: DIGEST }, answer({ error: "down" }, 500));
    await openBatch(withKey);
    await press(APPROVE);
    expect(await screen.findByText(/It may have gone through/)).toBeTruthy();
  });

  it("does not say that only the owner may build the manifest", async () => {
    show(batch({ approvals: 1 }), [approvedBy("owner")]);
    routes["POST /api/v1/admin/payouts/batches/7/manifest"] = stepUp(
      "payout.manifest.export",
      "payout-batch:7",
      {},
    );
    await openBatch(withKey);
    await act(async () => void fireEvent.click(screen.getByRole("button", { name: BUILD })));
    const text = await screen.findByText(/Build the SHADOW manifest of the payout batch/);
    expect(text.textContent).toMatch(/The owner's recorded account must have approved the batch/);
    expect(text.textContent).not.toMatch(/Only the owner/);
  });

  it("gives the manifest download a timeout and says so when it hangs", async () => {
    const csv = "# SHADOW payout manifest\n";
    const sha = await sha256Hex(csv);
    routes["GET /api/v1/admin/payouts/batches/7"] = detail(batch({ manifest_sha256: sha }));
    routes["GET /api/v1/admin/payouts/batches/7/manifest"] = () => {
      throw new DOMException("timed out", "TimeoutError");
    };
    await openBatch();
    fireEvent.click(await screen.findByRole("button", { name: "Download the shadow manifest (CSV)" }));
    expect(await screen.findByText(/Could not be loaded. Try again./)).toBeTruthy();
    expect(signals).toContain(true);
  });

  it("downloads the manifest only when its bytes have the recorded checksum", async () => {
    const csv = "# SHADOW payout manifest: nothing is paid\ninstruction,amount\ni1,10000.00\n";
    const sha = await sha256Hex(csv);
    routes["GET /api/v1/admin/payouts/batches/7"] = detail(batch({ manifest_sha256: sha }));
    routes["GET /api/v1/admin/payouts/batches/7/manifest"] = () => ({ status: 200, body: null, text: csv });
    const created: Blob[] = [];
    const realCreate = URL.createObjectURL;
    const realRevoke = URL.revokeObjectURL;
    URL.createObjectURL = (b: Blob) => (created.push(b), "blob:x");
    URL.revokeObjectURL = vi.fn();
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    await openBatch();
    fireEvent.click(await screen.findByRole("button", { name: "Download the shadow manifest (CSV)" }));
    await waitFor(() => expect(created).toHaveLength(1));
    expect(await created[0]!.text()).toBe(csv);
    expect(click).toHaveBeenCalledTimes(1);
    // a different file under the same record is refused
    routes["GET /api/v1/admin/payouts/batches/7/manifest"] = () => ({
      status: 200,
      body: null,
      text: csv + "x",
    });
    fireEvent.click(screen.getByRole("button", { name: "Download the shadow manifest (CSV)" }));
    expect(await screen.findByText(/does not match the checksum HyperChat recorded/)).toBeTruthy();
    expect(created).toHaveLength(1);
    click.mockRestore();
    URL.createObjectURL = realCreate;
    URL.revokeObjectURL = realRevoke;
  });

  it("shows the API's refusal sentence for an approval only the owner may make", async () => {
    // a step-up that is spent at once: the second request, with a grant, is refused
    routes["POST /api/v1/admin/payouts/batches/7/approve"] = () =>
      answer({ error: "Only the recorded owner account approves payout batches", code: "not_owner" }, 403);
    await openBatch(draft);
    await act(
      async () =>
        void fireEvent.click(
          screen.getByRole("button", { name: "Approve this batch (shadow, pays nothing)…" }),
        ),
    );
    expect(await screen.findByText("Only the recorded owner account approves payout batches")).toBeTruthy();
  });
});
