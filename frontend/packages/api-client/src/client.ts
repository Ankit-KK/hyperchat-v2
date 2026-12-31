import type { components, paths } from "./schema";

/** The DEV API. Production builds set NEXT_PUBLIC_API_BASE_URL; nothing here may name the production API host. */
export const DEV_API_BASE_URL = "https://api.quicktestspace.site";
export const DEFAULT_TIMEOUT_MS = 10_000;
/** Longer than the database lets a sign-out wait (15 s, roles.sql): then the API still says that it did not happen. */
const SIGN_OUT_TIMEOUT_MS = 20_000;

export type Schemas = components["schemas"];
type Method = "get" | "post" | "put" | "patch" | "delete";
type PathWith<M extends Method> = {
  [P in keyof paths]: paths[P] extends Record<M, object> ? P : never;
}[keyof paths];
type Op<P extends keyof paths, M extends Method> = paths[P] extends Record<M, infer O> ? O : never;
type Json<R> = R extends { content: { "application/json": infer B } } ? B : unknown;
type Success<O> = O extends { responses: infer R }
  ? Json<R extends { 200: infer S } ? S : R extends { 201: infer S } ? S : never>
  : never;
type PathParams<O> = O extends { parameters: { path: infer Q } } ? Q : never;
type Body<O> = O extends { requestBody?: { content: { "application/json": infer B } } } ? B : never;

/**
 * Why a request did not succeed. The API's error bodies are `{ error, code? }`; anything else (an HTML 502 from
 * the proxy, a 422 `{ detail }`) still yields `kind: "http"` with the status and a generic message.
 */
export type ApiError =
  | { kind: "unauthorized"; status: 401; error: string; code: string | null }
  | {
      kind: "http";
      status: number;
      error: string;
      code: string | null;
      /** Step-up errors (backend app/stepup/grants.py) name their reason, not a code: mfa_required, step_up_required... */
      reason?: string;
      /** With step_up_required: exactly the action, target and params to approve (never guessed by the client). */
      step_up?: StepUpAction;
    }
  | { kind: "timeout"; error: string }
  | { kind: "network"; error: string };

/** The action a passkey approves (backend app/stepup/canonical.py): checked again before any ceremony. */
export type StepUpAction = { action: string; target: string; params: Record<string, unknown> };
const isStepUp = (v: unknown): v is StepUpAction =>
  !!v &&
  typeof v === "object" &&
  typeof (v as StepUpAction).action === "string" &&
  typeof (v as StepUpAction).target === "string" &&
  !!(v as StepUpAction).params &&
  typeof (v as StepUpAction).params === "object" &&
  !Array.isArray((v as StepUpAction).params);

export type ApiResult<T> = { ok: true; status: number; data: T } | { ok: false; error: ApiError };

/** What `GET /auth/session`, `POST /auth/login` and `POST /auth/invites/accept` return (generated from the API). */
export type SignedIn = Schemas["SignedIn"];

export type ClientOptions = {
  baseUrl: string;
  timeoutMs?: number;
  fetch?: typeof fetch;
  /** Extra fetch options for every request, e.g. `{ cache: "no-store" }` in a Next.js server component. */
  init?: RequestInit;
};

/**
 * `credentials` defaults to "include" (the session tier). Donor, signup and overlay calls pass "omit": the API answers
 * those origins without Access-Control-Allow-Credentials, so a credentialed request would fail CORS.
 */
export type RequestOptions = {
  params?: Record<string, string>;
  /** Query string values, URL-encoded here (never a secret: status tokens and grants travel in headers). */
  query?: Record<string, string>;
  signal?: AbortSignal;
  init?: RequestInit;
  credentials?: RequestCredentials;
  /** A raw request body with its own Content-Type (donor uploads), sent instead of a JSON body. */
  raw?: { body: Blob; type: string };
  /** The success answer is a WebP picture, handed back as a data: URL (the apps' policies load no other foreign one). */
  picture?: boolean;
  /** This request's timeout, for a large upload; the client's default otherwise. */
  timeoutMs?: number;
};

/** A WebP answer as a data: URL; undefined for anything else (a proxy's page), so it never counts as a picture. */
async function webp(response: Response): Promise<string | undefined> {
  if (response.headers.get("content-type") !== "image/webp") return undefined;
  const bytes = new Uint8Array(await response.arrayBuffer());
  return `data:image/webp;base64,${btoa(Array.from(bytes, (b) => String.fromCharCode(b)).join(""))}`;
}

const WRITES = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export function createApiClient({
  baseUrl,
  timeoutMs = DEFAULT_TIMEOUT_MS,
  fetch: fetchImpl,
  init,
}: ClientOptions) {
  const base = baseUrl.replace(/\/+$/, "");
  let csrfToken: string | null = null; // memory only: never localStorage (frontend/README.md)

  /** One attempt, never retried: a repeated POST could duplicate a payment or an action (PDP §19). */
  async function request<T>(method: string, path: string, body?: unknown, opts: RequestOptions = {}) {
    const url =
      base +
      path.replace(/\{(\w+)\}/g, (_, name: string) => {
        const value = opts.params?.[name];
        if (value === undefined) throw new Error(`missing path parameter ${name} for ${path}`);
        return encodeURIComponent(value);
      }) +
      (opts.query ? `?${new URLSearchParams(opts.query)}` : "");
    const headers = new Headers(init?.headers);
    new Headers(opts.init?.headers).forEach((value, key) => headers.set(key, value));
    headers.set("accept", opts.picture ? "image/webp, application/json" : "application/json");
    if (opts.raw) headers.set("content-type", opts.raw.type);
    else if (body !== undefined) headers.set("content-type", "application/json");
    if (WRITES.has(method) && csrfToken) headers.set("x-csrf-token", csrfToken);

    const ms = opts.timeoutMs ?? timeoutMs;
    const timeout = AbortSignal.timeout(ms);
    const signal = opts.signal ? AbortSignal.any([opts.signal, timeout]) : timeout;
    let response: Response;
    try {
      response = await (fetchImpl ?? fetch)(url, {
        ...init,
        ...opts.init,
        method,
        headers,
        body: opts.raw ? opts.raw.body : body === undefined ? undefined : JSON.stringify(body),
        credentials: opts.credentials ?? "include",
        signal,
      });
    } catch (cause) {
      if (timeout.aborted) return fail({ kind: "timeout", error: `No answer within ${ms} ms` });
      if (opts.signal?.aborted) throw cause; // the caller cancelled: not an API outcome
      return fail({ kind: "network", error: "The API could not be reached" });
    }

    const parsed: unknown = await (opts.picture && response.ok ? webp(response) : response.json()).catch(
      () => undefined,
    );
    if (timeout.aborted) return fail({ kind: "timeout", error: `No answer within ${ms} ms` });
    if (response.ok) {
      if (parsed === undefined && response.status !== 204) {
        // A success page that is not JSON (a proxy page, a cut-off body, a CSV route): never hand back no data.
        return fail({
          kind: "http",
          status: response.status,
          error: "The API answered with an unreadable body",
          code: null,
        });
      }
      return { ok: true, status: response.status, data: parsed as T } as const;
    }
    const fields = typeof parsed === "object" && parsed !== null ? (parsed as Record<string, unknown>) : {};
    const wait = response.status === 429 ? Number(response.headers.get("retry-after")) : 0;
    const error =
      wait > 0 && (typeof fields.error !== "string" || fields.error === "Too many requests")
        ? `Too many requests. Try again in ${wait} second${wait === 1 ? "" : "s"}.`
        : typeof fields.error === "string"
          ? fields.error
          : `Request failed (HTTP ${response.status})`;
    const code = typeof fields.code === "string" ? fields.code : null;
    if (response.status === 401) return fail({ kind: "unauthorized", status: 401, error, code });
    return fail({
      kind: "http",
      status: response.status,
      error,
      code,
      ...(typeof fields.reason === "string" ? { reason: fields.reason } : {}),
      ...(isStepUp(fields.step_up) ? { step_up: fields.step_up } : {}),
    });
  }

  function fail(error: ApiError) {
    return { ok: false, error } as const;
  }

  async function remember(result: ApiResult<SignedIn>): Promise<ApiResult<SignedIn>> {
    if (result.ok) csrfToken = result.data.csrf_token;
    else if (result.error.kind === "unauthorized") csrfToken = null;
    return result;
  }

  return {
    get<P extends PathWith<"get">>(path: P, opts?: RequestOptions & { params?: PathParams<Op<P, "get">> }) {
      return request<Success<Op<P, "get">>>("GET", path, undefined, opts) as Promise<
        ApiResult<Success<Op<P, "get">>>
      >;
    },
    post<P extends PathWith<"post">>(path: P, body?: Body<Op<P, "post">>, opts?: RequestOptions) {
      return request<Success<Op<P, "post">>>("POST", path, body, opts) as Promise<
        ApiResult<Success<Op<P, "post">>>
      >;
    },
    put<P extends PathWith<"put">>(path: P, body?: Body<Op<P, "put">>, opts?: RequestOptions) {
      return request<Success<Op<P, "put">>>("PUT", path, body, opts) as Promise<
        ApiResult<Success<Op<P, "put">>>
      >;
    },
    patch<P extends PathWith<"patch">>(path: P, body?: Body<Op<P, "patch">>, opts?: RequestOptions) {
      return request<Success<Op<P, "patch">>>("PATCH", path, body, opts) as Promise<
        ApiResult<Success<Op<P, "patch">>>
      >;
    },
    delete<P extends PathWith<"delete">>(path: P, opts?: RequestOptions) {
      return request<Success<Op<P, "delete">>>("DELETE", path, undefined, opts) as Promise<
        ApiResult<Success<Op<P, "delete">>>
      >;
    },
    /** Signs in; the API sets its own HttpOnly cookie and returns the CSRF token kept for later writes. */
    async login(email: string, password: string) {
      return remember(
        (await request<SignedIn>("POST", "/api/v1/auth/login", { email, password })) as ApiResult<SignedIn>,
      );
    },
    /** The session bootstrap: who is signed in, plus a fresh CSRF token. 401 means signed out. */
    async session() {
      return remember((await request<SignedIn>("GET", "/api/v1/auth/session")) as ApiResult<SignedIn>);
    },
    /** Creates the account from an emailed invite and signs it in; keeps the CSRF token as login does. */
    async acceptInvite(token: string, password: string, username?: string) {
      return remember(
        (await request<SignedIn>("POST", "/api/v1/auth/invites/accept", {
          token,
          password,
          ...(username ? { username } : {}),
        })) as ApiResult<SignedIn>,
      );
    },
    /**
     * Signs out this session (`all`: every session of the account). The CSRF token is dropped only when the session
     * is gone (success or 401); after any other failure the session is still live and keeps working.
     */
    async logout(all = false) {
      const path = all ? "/api/v1/auth/logout-all" : "/api/v1/auth/logout";
      const result = await request<unknown>("POST", path, undefined, { timeoutMs: SIGN_OUT_TIMEOUT_MS });
      if (result.ok || result.error.kind === "unauthorized") csrfToken = null;
      return result;
    },
    hasCsrfToken: () => csrfToken !== null,
  };
}

export type ApiClient = ReturnType<typeof createApiClient>;
