/**
 * Canonical step-up actions, byte for byte as backend/app/stepup/canonical.py writes them (docs/admin-stepup.md,
 * tested against backend/tests/stepup/canonical_vectors.json). A passkey signs SHA-256("hyperchat-stepup-v1\n" ‖
 * canonical JSON); before any ceremony the browser rebuilds that challenge from the text the API sends and refuses to
 * sign unless it is exactly the action the administrator asked for, for this administrator, unexpired.
 */
export const DOMAIN = "hyperchat-stepup-v1\n";
const KEY = /^[a-z0-9_]{1,32}$/;

export class CanonicalError extends Error {}

function check(value: unknown, depth = 0): void {
  if (depth > 4) throw new CanonicalError("nested too deep");
  if (value === null || typeof value === "boolean") return;
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) throw new CanonicalError("only safe integers");
    return;
  }
  if (typeof value === "string") {
    const chars = [...value];
    if (chars.length > 512 || chars.some((c) => c.codePointAt(0)! < 0x20 || /^[\uD800-\uDFFF]$/.test(c)))
      throw new CanonicalError("string not allowed");
    return;
  }
  if (Array.isArray(value)) {
    if (value.length > 64) throw new CanonicalError("list too long");
    for (const item of value) check(item, depth + 1);
    return;
  }
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>);
    if (entries.length > 64) throw new CanonicalError("object too large");
    for (const [key, item] of entries) {
      if (!KEY.test(key)) throw new CanonicalError(`key not allowed: ${key}`);
      check(item, depth + 1);
    }
    return;
  }
  throw new CanonicalError(`type not allowed: ${typeof value}`);
}

function write(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(write).join(",")}]`;
  if (value !== null && typeof value === "object") {
    const object = value as Record<string, unknown>;
    // keys are [a-z0-9_]: UTF-16 order is code-point order, as Python's sort_keys
    return `{${Object.keys(object)
      .sort()
      .map((k) => `${JSON.stringify(k)}:${write(object[k])}`)
      .join(",")}}`;
  }
  return JSON.stringify(value); // strings: only '"' and '\' need escaping once control characters are refused
}

export function canonicalJson(value: unknown): string {
  check(value);
  return write(value);
}

const bytes = (text: string) => new TextEncoder().encode(text);
export async function sha256Hex(text: string): Promise<string> {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes(text)));
  return [...digest].map((b) => b.toString(16).padStart(2, "0")).join("");
}
export function b64url(data: Uint8Array): string {
  let binary = "";
  for (const b of data) binary += String.fromCharCode(b);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
export async function challengeOf(canonical: string): Promise<string> {
  return b64url(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes(DOMAIN + canonical))));
}

export type Expected = {
  purpose: "session" | "register" | "action";
  action: string;
  target: string;
  params: Record<string, unknown>;
  admin: string;
  rpId: string;
  challenge: string;
  now?: number;
};

/** null when `canonical` is exactly the expected action and `challenge` is its hash; else why not (never sign then). */
export async function ceremonyProblem(canonical: string, want: Expected): Promise<string | null> {
  try {
    return await problem(canonical, want);
  } catch {
    return "the action is not allowed"; // parameters outside the canonical rules
  }
}

async function problem(canonical: string, want: Expected): Promise<string | null> {
  let body: Record<string, unknown>;
  try {
    body = JSON.parse(canonical) as Record<string, unknown>;
    if (canonicalJson(body) !== canonical) return "the action is not in canonical form";
  } catch {
    return "the action could not be read";
  }
  if (body.v !== 1) return "unknown version";
  if (body.purpose !== want.purpose) return "another kind of approval";
  if (body.action !== want.action || body.target !== want.target) return "another action";
  if (canonicalJson(body.params) !== canonicalJson(want.params)) return "other parameters";
  if (body.params_hash !== (await sha256Hex(canonicalJson(want.params))))
    return "the parameter hash does not match";
  if (body.admin !== want.admin) return "another administrator";
  if (body.rp_id !== want.rpId) return "another site";
  const now = want.now ?? Math.floor(Date.now() / 1000);
  if (typeof body.expires_at !== "number" || body.expires_at <= now) return "the approval has expired";
  if ((await challengeOf(canonical)) !== want.challenge) return "the challenge does not match the action";
  return null;
}
