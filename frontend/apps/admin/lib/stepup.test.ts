// @vitest-environment jsdom
import type { ApiResult, StepUpAction } from "@hyperchat/api-client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { b64url, canonicalJson, challengeOf, sha256Hex } from "./canonical";
import { grantHeaders, registerPasskey, verifySession, withStepUp } from "./stepup";

const ADMIN = "6f1c2d3e-4a5b-4c6d-8e7f-001122334455";
const RP = "quicktestspace.site";
const GRANT = "grant-0f8fad5b-d9cb-469f";
const WANT: StepUpAction = {
  action: "creator.activate",
  target: "creator:c1",
  params: { expected_status: "pending" },
};
const EXPECT = { action: WANT.action, target: WANT.target };
const PURPOSE: Record<string, string> = { "session.aal2": "session", "mfa.register": "register" };

/** What the verifier would issue for `asked` (its canonical text and the challenge over it). */
async function issue(asked: StepUpAction, over: Record<string, unknown> = {}) {
  const now = Math.floor(Date.now() / 1000);
  const body = {
    v: 1,
    purpose: PURPOSE[asked.action] ?? "action",
    rp_id: RP,
    admin: ADMIN,
    session: "a".repeat(64),
    action: asked.action,
    target: asked.target,
    params: asked.params,
    params_hash: await sha256Hex(canonicalJson(asked.params)),
    nonce: "n",
    issued_at: now,
    expires_at: now + 180,
    ...over,
  };
  const canonical = canonicalJson(body);
  const challenge = await challengeOf(canonical);
  const key =
    asked.action === "mfa.register"
      ? {
          rp: { id: RP, name: "HyperChat" },
          user: { id: b64url(new Uint8Array([1])), name: "a", displayName: "a" },
          challenge,
          pubKeyCredParams: [],
        }
      : { rpId: RP, challenge, allowCredentials: [{ id: b64url(new Uint8Array([7])), type: "public-key" }] };
  return { challenge_id: "11111111-1111-4111-8111-111111111111", canonical, public_key: key };
}

const buf = (n: number) => new Uint8Array([n]).buffer;
const fakeCredential = {
  id: "cred",
  rawId: buf(7),
  type: "public-key",
  response: { clientDataJSON: buf(1), authenticatorData: buf(2), signature: buf(3), userHandle: null },
  getClientExtensionResults: () => ({}),
};
const calls: { path: string; body: unknown }[] = [];
let answers: Record<string, (body: unknown) => Promise<ApiResult<unknown>> | ApiResult<unknown>>;
const ok = (data: unknown): ApiResult<unknown> => ({ ok: true, status: 200, data });
const api = {
  post: async (path: string, body?: unknown) => {
    calls.push({ path, body });
    return answers[path]!(body);
  },
} as never;
const credentials = {
  get: vi.fn(async () => fakeCredential),
  create: vi.fn(async () => ({
    ...fakeCredential,
    response: { clientDataJSON: buf(1), attestationObject: buf(4), getTransports: () => ["internal"] },
  })),
};

beforeEach(() => {
  calls.length = 0;
  credentials.get.mockClear();
  credentials.create.mockClear();
  sessionStorage.clear();
  localStorage.clear();
  vi.stubGlobal("location", { hostname: `admin.${RP}` });
  answers = {
    "/api/v1/auth/mfa/assertion/options": async (body) => ok(await issue(body as StepUpAction)),
    "/api/v1/auth/mfa/registration/options": async () =>
      ok(await issue({ action: "mfa.register", target: "self", params: {} })),
    "/api/v1/auth/mfa/assertion/verify": async () =>
      ok({
        grant_id: GRANT,
        action: WANT.action,
        target: WANT.target,
        params_hash: await sha256Hex(canonicalJson(WANT.params)),
      }),
    "/api/v1/auth/mfa/registration/verify": () =>
      ok({ credential: "c", fingerprint: "SHA256:ab", status: "pending" }),
  };
});
afterEach(() => vi.unstubAllGlobals());

const stepUpRequired = (step_up: StepUpAction): ApiResult<unknown> => ({
  ok: false,
  error: {
    kind: "http",
    status: 403,
    error: "Approve this action with your passkey",
    code: null,
    reason: "step_up_required",
    step_up,
  },
});

describe("withStepUp", () => {
  it("approves exactly the API's action, then sends the request once more with that one grant", async () => {
    const sent: (string | null)[] = [];
    const send = async (grant: string | null) => {
      sent.push(grant);
      return grant ? ok({ result: "activated" }) : stepUpRequired(WANT);
    };
    const approve = vi.fn(async () => true);
    const logs = vi.spyOn(console, "log");
    const r = await withStepUp({
      send,
      expect: EXPECT,
      approve: approve,
      api,
      admin: ADMIN,
      credentials: credentials as never,
    });
    expect(r).toEqual(ok({ result: "activated" }));
    expect(approve).toHaveBeenCalledWith(WANT);
    expect(calls[0]).toEqual({ path: "/api/v1/auth/mfa/assertion/options", body: WANT });
    expect(credentials.get).toHaveBeenCalledTimes(1);
    expect(sent).toEqual([null, GRANT]);
    expect(grantHeaders(GRANT)).toEqual({ headers: { "x-step-up-grant": GRANT } });
    expect(
      JSON.stringify(logs.mock.calls) + JSON.stringify({ ...sessionStorage, ...localStorage }),
    ).not.toContain(GRANT);
  });

  it("never retries more than once, even when the API asks again", async () => {
    const send = vi.fn(async () => stepUpRequired(WANT));
    const r = await withStepUp({
      send,
      expect: EXPECT,
      approve: async () => true,
      api,
      admin: ADMIN,
      credentials: credentials as never,
    });
    expect(send).toHaveBeenCalledTimes(2);
    expect(!r.ok && r.error.kind === "http" && r.error.reason).toBe("step_up_required");
  });

  it("sends nothing more when the administrator declines", async () => {
    const send = vi.fn(async () => stepUpRequired(WANT));
    const r = await withStepUp({
      send,
      expect: EXPECT,
      approve: async () => false,
      api,
      admin: ADMIN,
      credentials: credentials as never,
    });
    expect(send).toHaveBeenCalledTimes(1);
    expect(calls).toEqual([]);
    expect(!r.ok && r.error.kind === "http" && r.error.code).toBe("step_up_not_approved");
  });

  it("does not sign when the API's ceremony is for anything else", async () => {
    for (const tamper of [
      async () => ok(await issue({ ...WANT, params: { expected_status: "suspended" } })),
      async () => ok(await issue(WANT, { admin: "00000000-0000-4000-8000-000000000000" })),
      async () =>
        ok({ ...(await issue(WANT)), public_key: { ...(await issue(WANT)).public_key, challenge: "AAAA" } }),
      async () => ok(await issue(WANT, { expires_at: 1 })),
    ]) {
      answers["/api/v1/auth/mfa/assertion/options"] = tamper;
      const send = vi.fn(async (grant: string | null) => (grant ? ok({}) : stepUpRequired(WANT)));
      const r = await withStepUp({
        send,
        expect: EXPECT,
        approve: async () => true,
        api,
        admin: ADMIN,
        credentials: credentials as never,
      });
      expect(send).toHaveBeenCalledTimes(1);
      expect(!r.ok && r.error.error).toMatch(/Passkey approval stopped/);
    }
    expect(credentials.get).not.toHaveBeenCalled();
  });

  it("does not send a grant that binds another action", async () => {
    answers["/api/v1/auth/mfa/assertion/verify"] = () =>
      ok({ grant_id: GRANT, action: WANT.action, target: WANT.target, params_hash: "0".repeat(64) });
    const send = vi.fn(async (grant: string | null) => (grant ? ok({}) : stepUpRequired(WANT)));
    const r = await withStepUp({
      send,
      expect: EXPECT,
      approve: async () => true,
      api,
      admin: ADMIN,
      credentials: credentials as never,
    });
    expect(send).toHaveBeenCalledTimes(1);
    expect(!r.ok && r.error.error).toMatch(/does not match/);
  });

  it("passes any other answer through untouched (mfa_required, success, other errors)", async () => {
    const mfa: ApiResult<unknown> = {
      ok: false,
      error: {
        kind: "http",
        status: 403,
        error: "Verify with your passkey to continue",
        code: null,
        reason: "mfa_required",
      },
    };
    for (const answer of [
      mfa,
      ok({ fine: true }),
      { ok: false, error: { kind: "network", error: "x" } } as ApiResult<unknown>,
    ]) {
      const send = vi.fn(async () => answer);
      expect(
        await withStepUp({
          send,
          expect: EXPECT,
          approve: async () => true,
          api,
          admin: ADMIN,
          credentials: credentials as never,
        }),
      ).toBe(answer);
      expect(send).toHaveBeenCalledTimes(1);
    }
    expect(calls).toEqual([]);
  });

  it("stops before the approval when the API names another action or target than the caller expects", async () => {
    for (const expected of [
      { action: "application.approve" },
      { action: WANT.action, target: "creator:other" },
    ]) {
      const send = vi.fn(async () => stepUpRequired(WANT));
      const approve = vi.fn(async () => true);
      const r = await withStepUp({
        send,
        expect: expected,
        approve,
        api,
        admin: ADMIN,
        credentials: credentials as never,
      });
      expect(approve).not.toHaveBeenCalled();
      expect(send).toHaveBeenCalledTimes(1);
      expect(!r.ok && r.error.error).toMatch(/different action/);
    }
    expect(calls).toEqual([]);
    const other = await withStepUp({
      send: async () => stepUpRequired(WANT),
      expect: { action: WANT.action, params: { reason: "what was typed" } },
      approve: async () => true,
      api,
      admin: ADMIN,
      credentials: credentials as never,
    });
    expect(!other.ok && other.error.error).toMatch(/other values than the ones entered/);
    expect(calls).toEqual([]);
    const send = vi.fn(async (grant: string | null) => (grant ? ok({}) : stepUpRequired(WANT)));
    const r = await withStepUp({
      send,
      expect: { action: WANT.action },
      approve: async () => true,
      api,
      admin: ADMIN,
      credentials: credentials as never,
    });
    expect(r.ok).toBe(true); // the action alone is enough when the caller does not know the target
  });

  it("refuses a passkey for another site", async () => {
    vi.stubGlobal("location", { hostname: "evil.example" });
    const send = vi.fn(async () => stepUpRequired(WANT));
    const r = await withStepUp({
      send,
      expect: EXPECT,
      approve: async () => true,
      api,
      admin: ADMIN,
      credentials: credentials as never,
    });
    expect(!r.ok && r.error.error).toMatch(/another site/);
    expect(credentials.get).not.toHaveBeenCalled();
  });
});

describe("session verification and a new passkey", () => {
  it("verifies the session with exactly session.aal2 and adds a passkey with mfa.register", async () => {
    expect((await verifySession(api, ADMIN, credentials as never)).ok).toBe(true);
    expect(calls[0]).toEqual({
      path: "/api/v1/auth/mfa/assertion/options",
      body: { action: "session.aal2", target: "session", params: {} },
    });
    const verify = calls.find((c) => c.path.endsWith("assertion/verify"))!.body as {
      credential: { response: object };
    };
    expect(verify.credential.response).toEqual({
      clientDataJSON: "AQ",
      authenticatorData: "Ag",
      signature: "Aw",
    });
    const added = await registerPasskey(api, ADMIN, credentials as never);
    expect(added.ok && added.data.status).toBe("pending");
    expect(credentials.create).toHaveBeenCalledTimes(1);
    const sent = calls.find((c) => c.path.endsWith("registration/verify"))!.body as {
      credential: { response: object };
    };
    expect(sent.credential.response).toEqual({
      clientDataJSON: "AQ",
      attestationObject: "BA",
      transports: ["internal"],
    });
  });

  it("reports a cancelled passkey prompt without sending anything", async () => {
    credentials.get.mockRejectedValueOnce(new DOMException("cancelled", "NotAllowedError"));
    const r = await verifySession(api, ADMIN, credentials as never);
    expect(!r.ok && r.text).toMatch(/not used/);
    expect(calls.map((c) => c.path)).toEqual(["/api/v1/auth/mfa/assertion/options"]);
  });
});
