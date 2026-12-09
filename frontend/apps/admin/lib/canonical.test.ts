import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { canonicalJson, ceremonyProblem, challengeOf, DOMAIN, sha256Hex } from "./canonical";

// The backend's own vectors (backend/tests/stepup/test_canonical.py keeps them current): byte for byte.
const file = JSON.parse(
  readFileSync(new URL("../../../../backend/tests/stepup/canonical_vectors.json", import.meta.url), "utf-8"),
) as {
  domain: string;
  vectors: {
    name: string;
    action: string;
    target: string;
    params: Record<string, unknown>;
    rp_id: string;
    admin: string;
    session_id: string;
    now: number;
    nonce: string;
    canonical: string;
    params_hash: string;
    challenge_b64url: string;
    session_ref: string;
  }[];
};
const PURPOSE: Record<string, "session" | "register" | "action"> = {
  "session.aal2": "session",
  "mfa.register": "register",
};
const purposeOf = (action: string) => PURPOSE[action] ?? "action";

describe("canonical step-up actions", () => {
  it("uses the backend's domain separator", () => {
    expect(file.domain).toBe(DOMAIN);
    expect(file.vectors.length).toBeGreaterThanOrEqual(4);
  });

  it.each(file.vectors.map((v) => [v.name, v] as const))(
    "reproduces the %s vector byte for byte",
    async (_n, v) => {
      expect(await sha256Hex(v.session_id)).toBe(v.session_ref);
      expect(await sha256Hex(canonicalJson(v.params))).toBe(v.params_hash);
      const body = {
        v: 1,
        purpose: purposeOf(v.action),
        rp_id: v.rp_id,
        admin: v.admin,
        session: v.session_ref,
        action: v.action,
        target: v.target,
        params: v.params,
        params_hash: v.params_hash,
        nonce: v.nonce,
        issued_at: v.now,
        expires_at: v.now + 180,
      };
      expect(canonicalJson(body)).toBe(v.canonical);
      expect(await challengeOf(v.canonical)).toBe(v.challenge_b64url);
      const want = {
        purpose: purposeOf(v.action),
        action: v.action,
        target: v.target,
        params: v.params,
        admin: v.admin,
        rpId: v.rp_id,
        challenge: v.challenge_b64url,
        now: v.now,
      };
      expect(await ceremonyProblem(v.canonical, want)).toBeNull();
    },
  );

  it("refuses to sign anything but exactly the action asked for", async () => {
    const v = file.vectors.find((x) => x.action === "creator.activate")!;
    const want = {
      purpose: "action" as const,
      action: v.action,
      target: v.target,
      params: v.params,
      admin: v.admin,
      rpId: v.rp_id,
      challenge: v.challenge_b64url,
      now: v.now,
    };
    const cases: [object, RegExp][] = [
      [{ action: "creator.reactivate" }, /another action/],
      [{ target: "creator:other" }, /another action/],
      [{ params: { ...v.params, expected_status: "suspended" } }, /other parameters/],
      [{ admin: "00000000-0000-4000-8000-000000000000" }, /another administrator/],
      [{ rpId: "evil.example" }, /another site/],
      [{ now: v.now + 180 }, /expired/],
      [{ challenge: file.vectors[0]!.challenge_b64url }, /challenge does not match/],
      [{ purpose: "session" }, /another kind/],
    ];
    for (const [change, why] of cases)
      expect(await ceremonyProblem(v.canonical, { ...want, ...change })).toMatch(why);
    expect(await ceremonyProblem(v.canonical.replace("{", "{ "), want)).toMatch(/canonical form/);
    expect(await ceremonyProblem("not json", want)).toMatch(/could not be read/);
  });

  it.each([
    { x: 1.5 },
    { x: Number.NaN },
    { x: 2 ** 53 },
    { Bad: 1 },
    { ["x".repeat(33)]: 1 },
    { x: "\n" },
    { x: "\ud800" },
    { x: { a: { b: { c: { d: { e: 1 } } } } } },
    { x: "y".repeat(513) },
  ])("refuses values a browser could serialize differently: %o", (params) => {
    expect(() => canonicalJson(params)).toThrow();
  });

  it("counts characters, not UTF-16 units, as the backend does", () => {
    expect(() => canonicalJson({ x: "😀".repeat(512) })).not.toThrow();
    expect(canonicalJson({ b: [true, null, -3], a: 'é"\\' })).toBe('{"a":"é\\"\\\\","b":[true,null,-3]}');
  });
});
