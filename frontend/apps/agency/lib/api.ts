"use client";

import { createApiClient, DEV_API_BASE_URL, type ApiResult, type components } from "@hyperchat/api-client";
import { isRestrictedRefusal } from "./access";
import type { Payment, Payouts } from "./payouts";

/** Inlined at build time; every non-production build uses the DEV API (frontend/README.md). */
export const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL || DEV_API_BASE_URL;

/**
 * Only /api/v1/agency/* routes: the client's own login() and session() are the creator routes and are never called
 * here. The agency session is the API's __Host-hc_agency cookie (HttpOnly, set by the API); the CSRF token it returns
 * stays in this module's memory, never browser storage, and goes with every write.
 */
const client = createApiClient({ baseUrl: API_BASE_URL, init: { cache: "no-store" } });
let csrf: string | null = null;
const withCsrf = (headers: Record<string, string> = {}) => ({
  init: { headers: csrf ? { ...headers, "x-csrf-token": csrf } : headers },
});

export type Principal = {
  account: { id: string; email: string; role: string };
  /** portal_access (0080): "full" or "restricted"; absent from an API before 0080 (full). */
  agency: { id: string; name: string; status: string; portal_access?: string };
  session_expires_at: string;
};
type Counts = Record<string, number>;
export type Dashboard = {
  agency: Principal["agency"];
  invitations: Counts;
  affiliations: Counts;
  /** 0103: payout availability for the agency's country; absent from an API before it. */
  payouts?: Payouts;
};
export type Invitation = {
  id: string;
  email: string;
  created_at: string;
  expires_at: string;
  status: string;
};
export type NewInvitation = { id: string; expires_at: string; url: string };
export type Balance = {
  currency: string;
  eligible_minor: number;
  reserved_minor: number;
  available_minor: number;
  threshold_minor: number | null;
  paid_minor?: number;
};
export type Invoice = {
  id: string;
  currency: string;
  amount_minor: number;
  invoice_number: string;
  invoice_date: string;
  state: string;
  document_state: string;
  decision_reason: string | null;
  decided_at: string | null;
  created_at: string;
  /** 0106: the live payment of a paid invoice, else null. */
  payment?: Payment | null;
};
export type Upload = { document_id: string; upload_url: string; content_type: string; size: number };
/** The API types this request body (InvoiceIn); its responses are untyped in the schema, hence the types above. */
export type InvoiceBody = components["schemas"]["InvoiceIn"];

/** Told when any call answers 403 agency_restricted (the agency's access changed): the portal reads the session again. */
const restricted = new Set<() => void>();
export function onRestricted(listener: () => void): () => void {
  restricted.add(listener);
  return () => void restricted.delete(listener);
}
const as = async <T>(call: Promise<unknown>) => {
  const result = (await call) as ApiResult<T>;
  if (isRestrictedRefusal(result)) restricted.forEach((listener) => listener());
  return result;
};

async function keepCsrf<T extends { csrf_token?: string }>(call: Promise<ApiResult<T>>) {
  const result = await call;
  if (result.ok && result.data.csrf_token) csrf = result.data.csrf_token;
  else if (!result.ok && result.error.kind === "unauthorized") csrf = null;
  return result;
}

export type RosterCreator = {
  invitation_id: string;
  display_name: string | null; // null while in review or refused: never anyone else's identity
  onboarding: string | null; // applied, declined, onboarding, active, inactive
  partnership: string; // pending, active, closed, terminated
  joined_at: string;
  ended_at: string | null;
};
/** 0120: the agency's own requests to end a partnership; never the creator's, and never HyperChat's note. */
export type TerminationRequest = {
  id: string;
  invitation_id: string;
  state: string; // open, withdrawn, approved, refused, closed
  reason: string | null;
  created_at: string;
  closed_at: string | null;
};
export type Agreement = {
  invitation_id: string;
  display_name: string | null;
  partnership: string;
  agreement: { version: string; sha256: string; accepted_at: string };
  rate: { current_bp: number | null; schedule: { rate_bp: number; effective_from: string }[] };
  ended_at: string | null;
};
/** 0119: the organisation is read only here; `logo` says whether there is one (the picture itself: agency.logo). */
export type Profile = {
  organization: { name: string; country_code: string; status: string };
  website: string | null;
  social_links: string[];
  description: string;
  contact: { name: string; email: string; phone: string | null };
  logo: { url: string; width: number; height: number; expires_in: number } | null;
  updated_at: string;
};
export type ProfilePatch = components["schemas"]["ProfilePatch"];
type ProfileAnswer = { profile: Profile; changed: string[] };
const pageQuery = (limit: number, offset: number) => ({
  query: { limit: String(limit), offset: String(offset) },
});

export const agency = {
  creators: (limit: number, offset: number) =>
    as<{ creators: RosterCreator[]; total: number }>(
      client.get("/api/v1/agency/creators", pageQuery(limit, offset)),
    ),
  agreements: (limit: number, offset: number) =>
    as<{ agreements: Agreement[]; total: number }>(
      client.get("/api/v1/agency/agreements", pageQuery(limit, offset)),
    ),
  profile: () => as<{ profile: Profile }>(client.get("/api/v1/agency/profile")),
  /** The own logo as a data: URL. */
  logo: () => as<string>(client.get("/api/v1/agency/profile/logo", { picture: true })),
  /** Only the fields sent change; `changed` names those that did. */
  saveProfile: (body: ProfilePatch) =>
    as<ProfileAnswer>(client.patch("/api/v1/agency/profile", body, withCsrf())),
  uploadLogo: (file: File) =>
    as<ProfileAnswer>(
      client.put("/api/v1/agency/profile/logo", undefined, {
        ...withCsrf(),
        raw: { body: file, type: file.type },
        timeoutMs: 60_000,
      }),
    ),
  /** Who is signed in, and a fresh CSRF token. 401 means signed out. */
  session: () => keepCsrf(as<Principal & { csrf_token: string }>(client.get("/api/v1/agency/auth/session"))),
  login: (email: string, password: string) =>
    keepCsrf(as<{ csrf_token: string }>(client.post("/api/v1/agency/auth/login", { email, password }))),
  acceptInvite: (token: string, password: string) =>
    keepCsrf(
      as<{ csrf_token: string }>(client.post("/api/v1/agency/auth/invites/accept", { token, password })),
    ),
  /** Always the same answer whether or not an agency account has this address (migration 0079). */
  forgotPassword: (email: string) =>
    as<{ message: string }>(client.post("/api/v1/agency/auth/password/forgot", { email })),
  /** Spends the emailed link once; every agency session of the account is signed out. */
  resetPassword: (token: string, newPassword: string) =>
    as<{ message: string }>(
      client.post("/api/v1/agency/auth/password/reset", { token, new_password: newPassword }),
    ),
  async logout() {
    const result = await as<{ success: boolean }>(
      client.post("/api/v1/agency/auth/logout", undefined, withCsrf()),
    );
    if (result.ok) csrf = null;
    return result;
  },
  dashboard: () => as<Dashboard>(client.get("/api/v1/agency/dashboard")),
  invitations: (limit: number, offset: number) =>
    as<{ invitations: Invitation[] }>(client.get("/api/v1/agency/invitations", pageQuery(limit, offset))),
  invite: (email: string) =>
    as<NewInvitation>(client.post("/api/v1/agency/invitations", { email }, withCsrf())),
  revoke: (id: string) =>
    as<{ id: string; status: string }>(
      client.post("/api/v1/agency/invitations/{invitation_id}/revoke", undefined, {
        ...withCsrf(),
        params: { invitation_id: id },
      }),
    ),
  terminationRequests: () =>
    as<{ requests: TerminationRequest[] }>(client.get("/api/v1/agency/termination-requests")),
  requestTermination: (invitationId: string, reason: string | null) =>
    as<{ request: TerminationRequest }>(
      client.post(
        "/api/v1/agency/invitations/{invitation_id}/termination-request",
        { reason },
        { ...withCsrf(), params: { invitation_id: invitationId } },
      ),
    ),
  withdrawTermination: (id: string) =>
    as<{ id: string; state: string }>(
      client.post("/api/v1/agency/termination-requests/{request_id}/withdraw", undefined, {
        ...withCsrf(),
        params: { request_id: id },
      }),
    ),
  invoices: () => as<{ balance: Balance[]; invoices: Invoice[] }>(client.get("/api/v1/agency/invoices")),
  upload: (size: number) =>
    as<Upload>(client.post("/api/v1/agency/invoices/documents", { size }, withCsrf())),
  submit: (body: InvoiceBody, idempotencyKey: string) =>
    as<{ id: string; result: string }>(
      client.post("/api/v1/agency/invoices", body, withCsrf({ "Idempotency-Key": idempotencyKey })),
    ),
  document: (id: string) =>
    as<{ url: string; expires_in: number }>(
      client.get("/api/v1/agency/invoices/{invoice_id}/document", { params: { invoice_id: id } }),
    ),
};
