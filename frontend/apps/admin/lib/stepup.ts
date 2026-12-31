"use client";

import type { ApiError, ApiResult, StepUpAction } from "@hyperchat/api-client";
import type { AdminApi } from "./api";
import { canonicalJson, ceremonyProblem, sha256Hex } from "./canonical";
import { credentialJson, creationOptions, requestOptions } from "./webauthn";

/**
 * Passkey ceremonies and the step-up wrapper (docs/admin-stepup.md). The API and the isolated verifier stay the
 * authority; the browser's part is to refuse to sign anything but the action the administrator asked for, and to send a
 * grant once, for that one request. A grant lives only in a local variable: never stored, logged, shown or reused.
 */
type Json = Record<string, unknown>;
export type Ceremony = { ok: true; data: Json } | { ok: false; text: string };
type Options = { challenge_id: string; canonical: string; public_key: Json };

const SESSION: StepUpAction = { action: "session.aal2", target: "session", params: {} };
const REGISTER: StepUpAction = { action: "mfa.register", target: "self", params: {} };
const refused = (why: string): Ceremony => ({ ok: false, text: `Passkey approval stopped: ${why}.` });
const failed = (r: ApiResult<unknown>): Ceremony =>
  ({ ok: false, text: r.ok ? "Unexpected answer." : r.error.error }) as Ceremony;

/**
 * One ceremony: options for exactly `want`, the canonical action checked against it (who, what, which site, when, and
 * the challenge), then the passkey, then the verifier's answer. `purpose` "register" adds a passkey (stored pending).
 */
export async function ceremony(
  api: AdminApi,
  purpose: "session" | "register" | "action",
  want: StepUpAction,
  admin: string,
  credentials: CredentialsContainer = navigator.credentials,
): Promise<Ceremony> {
  const asked =
    purpose === "register"
      ? await api.post("/api/v1/auth/mfa/registration/options")
      : await api.post("/api/v1/auth/mfa/assertion/options", want);
  if (!asked.ok) return failed(asked);
  const options = asked.data as unknown as Options;
  const key = options.public_key ?? {};
  const rpId = String(purpose === "register" ? (key.rp as Json | undefined)?.id : key.rpId);
  const host = window.location.hostname;
  if (host !== rpId && !host.endsWith(`.${rpId}`)) return refused("the passkey belongs to another site");
  const problem = await ceremonyProblem(String(options.canonical), {
    purpose,
    ...want,
    admin,
    rpId,
    challenge: String(key.challenge),
  });
  if (problem) return refused(problem);
  let credential: Credential | null;
  try {
    credential =
      purpose === "register"
        ? await credentials.create({ publicKey: creationOptions(key) })
        : await credentials.get({ publicKey: requestOptions(key) });
  } catch {
    return { ok: false, text: "The passkey was not used (cancelled or not available on this device)." };
  }
  if (!credential) return { ok: false, text: "The passkey was not used." };
  const body = {
    challenge_id: options.challenge_id,
    credential: credentialJson(credential as PublicKeyCredential),
  };
  const done =
    purpose === "register"
      ? await api.post("/api/v1/auth/mfa/registration/verify", body)
      : await api.post("/api/v1/auth/mfa/assertion/verify", body);
  return done.ok ? { ok: true, data: done.data as unknown as Json } : failed(done);
}

export const verifySession = (api: AdminApi, admin: string, c?: CredentialsContainer) =>
  ceremony(api, "session", SESSION, admin, c);
export const registerPasskey = (api: AdminApi, admin: string, c?: CredentialsContainer) =>
  ceremony(api, "register", REGISTER, admin, c);

type Refusal = { ok: false; error: Extract<ApiError, { kind: "http" }> };

/**
 * What the caller knows it is doing: the action name, the target when it knows it (e.g. "application:<id>"), and any
 * parameters it worked out itself from what was typed.
 */
export type Expected = { action: string; target?: string; params?: Record<string, unknown> };

/** The same action, value for value, as the passkey signs it. A value that cannot be signed is never the same. */
function same(a: StepUpAction, b: StepUpAction): boolean {
  try {
    return (
      a.action === b.action && a.target === b.target && canonicalJson(a.params) === canonicalJson(b.params)
    );
  } catch {
    return false;
  }
}

/**
 * The step-up wrapper. `send(grant)` makes the protected request, with `X-Step-Up-Grant` when a grant is given. On
 * 403 step_up_required the API's {action, target, params} must be the action the caller `expect`s (and its target,
 * and params, when given): anything else stops before the approval is even shown. Then the administrator is shown the exact
 * values (`approve`), a ceremony runs for exactly that, the grant is checked to bind that same action, and the
 * request is sent ONCE more with it. Any other answer, a declined approval or a failed check returns without a retry.
 *
 * `preview` (left out only for an action the API binds to a passkey in every enforcement state) is approved before the
 * FIRST request: the page asks first, so nothing is sent before the approval. When the API asks for exactly those
 * values, that approval counts and there is no second one.
 */
export async function withStepUp<T>({
  send,
  expect,
  preview,
  approve,
  api,
  admin,
  credentials,
}: {
  send: (grant: string | null) => Promise<ApiResult<T>>;
  expect: Expected;
  preview?: StepUpAction;
  approve: (action: StepUpAction) => Promise<boolean>;
  api: AdminApi;
  admin: string;
  credentials?: CredentialsContainer;
}): Promise<ApiResult<T> | Refusal> {
  const stop = (error: string): Refusal => ({
    ok: false,
    error: { kind: "http", status: 403, error, code: "step_up_not_approved" },
  });
  if (preview && !(await approve(preview))) return stop("The action was not approved.");
  const first = await send(null);
  if (first.ok || first.error.kind !== "http" || first.error.reason !== "step_up_required") return first;
  const want = first.error.step_up;
  if (!want) return first;
  if (want.action !== expect.action || (expect.target !== undefined && want.target !== expect.target))
    return stop("HyperChat asked to approve a different action, so nothing was approved or sent.");
  if (Object.entries(expect.params ?? {}).some(([key, value]) => want.params[key] !== value))
    return stop(
      "HyperChat asked to approve other values than the ones entered, so nothing was approved or sent.",
    );
  if (!(preview && same(preview, want)) && !(await approve(want)))
    return stop("The action was not approved.");
  const done = await ceremony(api, "action", want, admin, credentials);
  if (!done.ok) return stop(done.text);
  const grant = done.data;
  let hash: string;
  try {
    hash = await sha256Hex(canonicalJson(want.params));
  } catch {
    return stop("The action's parameters cannot be approved.");
  }
  if (
    grant.action !== want.action ||
    grant.target !== want.target ||
    grant.params_hash !== hash ||
    typeof grant.grant_id !== "string"
  )
    return stop("The approval does not match the action."); // never sent with another request
  return send(grant.grant_id);
}

/** The grant header for a protected request (`send` above). */
export const grantHeaders = (grant: string | null): RequestInit =>
  grant ? { headers: { "x-step-up-grant": grant } } : {};
