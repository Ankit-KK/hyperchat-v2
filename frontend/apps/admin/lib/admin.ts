"use client";

import type { ApiResult, components } from "@hyperchat/api-client";
import type { DocumentKind } from "./transfers";
import { adminApi } from "./api";
import { grantHeaders } from "./stepup";

/**
 * Applications and invitations (phase 5b). These answers are untyped dicts in the OpenAPI document, so they are typed
 * here from backend/app/admin/applications.py (_COLS, get, invite_delivery), admin/repository.py (_INVITE_COLS,
 * _CREATOR_COLS) and auth/service.py (invites). Ids travel in paths; applicant data never goes into a page URL.
 */
export type Application = {
  id: string;
  name: string;
  email: string;
  mobile_number: string | null;
  youtube_channel: string | null;
  instagram_handle: string | null;
  created_at: string;
  review_status: string; // submitted, legacy_unreviewed, approved, rejected
  reviewed_by: string | null;
  reviewed_at: string | null;
  rejection_reason: string | null;
  streamer_id: string | null;
  invite_id: string | null;
};
export type ReviewEvent = {
  action: string;
  actor_user_id: string | null;
  note: string | null;
  streamer_id: string | null;
  invite_id: string | null;
  created_at: string;
};
export type ApplicationDetail = {
  application: Application;
  events: ReviewEvent[];
  invite: {
    id: string;
    expires_at: string;
    accepted_at: string | null;
    revoked_at: string | null;
    accepted_user_id: string | null;
  } | null;
  invite_delivery: { status: string | null; auto_attempts: number; last_failure: string | null };
};
export type Invite = {
  id: string;
  email: string;
  role: string;
  streamer_id: string | null;
  invited_by: string | null;
  created_at: string;
  expires_at: string;
  accepted_at: string | null;
  revoked_at: string | null;
  status: string; // pending, accepted, revoked, expired
};
/** accept_url only where HYPERCHAT_AUTH_RETURN_INVITE_LINKS is on (never in production): shown once, hidden. */
export type Issued = { invite_id: string; expires_at: string; accept_url?: string };
/** razorpay_account is left out: the API's only value is its default, "primary" (it still has to be configured). */
export type Approval = { slug: string; name: string; order_prefix?: string; brand_color?: string };

const cast = <T>(r: ApiResult<unknown>) => r as ApiResult<T>;
const id = (signup_id: string) => ({ params: { signup_id } });

export const admin = {
  applications: async (status: string, offset: number) =>
    cast<{ applications: Application[]; total: number }>(
      await adminApi.get("/api/v1/admin/applications", {
        query: { status, limit: "50", offset: String(offset) },
      }),
    ),
  application: async (signupId: string) =>
    cast<ApplicationDetail>(await adminApi.get("/api/v1/admin/applications/{signup_id}", id(signupId))),
  approve: async (signupId: string, body: Approval, grant: string | null) =>
    cast<ApplicationDetail>(
      await adminApi.post(
        "/api/v1/admin/applications/{signup_id}/approve",
        { razorpay_account: "primary", ...body },
        {
          ...id(signupId),
          init: grantHeaders(grant),
          timeoutMs: LOCK_WAIT_MS,
        },
      ),
    ),
  reject: async (signupId: string, reason: string, grant: string | null) =>
    cast<ApplicationDetail>(
      await adminApi.post(
        "/api/v1/admin/applications/{signup_id}/reject",
        { reason },
        {
          ...id(signupId),
          init: grantHeaders(grant),
          timeoutMs: LOCK_WAIT_MS,
        },
      ),
    ),
  reopen: async (signupId: string, note: string | null, grant: string | null) =>
    cast<ApplicationDetail>(
      await adminApi.post(
        "/api/v1/admin/applications/{signup_id}/reopen",
        { note },
        {
          ...id(signupId),
          init: grantHeaders(grant),
          timeoutMs: LOCK_WAIT_MS,
        },
      ),
    ),
  note: async (signupId: string, note: string) =>
    cast<ApplicationDetail>(
      await adminApi.post(
        "/api/v1/admin/applications/{signup_id}/notes",
        { note },
        { ...id(signupId), timeoutMs: LOCK_WAIT_MS },
      ),
    ),
  invite: async (signupId: string, grant: string | null) =>
    cast<Issued & { replaced_invites: number }>(
      await adminApi.post("/api/v1/admin/applications/{signup_id}/invite", undefined, {
        ...id(signupId),
        init: grantHeaders(grant),
        timeoutMs: LOCK_WAIT_MS,
      }),
    ),
  invites: async (status: "pending" | "all", offset: number) =>
    cast<{ invites: Invite[]; total: number }>(
      await adminApi.get("/api/v1/admin/invites", page(offset, { status })),
    ),
  revokeInvite: async (inviteId: string) =>
    cast<{ success: boolean }>(
      await adminApi.post("/api/v1/admin/invites/{invite_id}/revoke", undefined, {
        params: { invite_id: inviteId },
        timeoutMs: LOCK_WAIT_MS,
      }),
    ),
  createInvite: async (
    body: { email: string; role: string; streamer_id: string | null },
    grant: string | null,
  ) =>
    cast<Issued>(
      await adminApi.post("/api/v1/auth/invites", body, {
        init: grantHeaders(grant),
        timeoutMs: LOCK_WAIT_MS,
      }),
    ),
};

/**
 * What an answer means for the screen. "signedOut": the session is gone (sign-in). "passkey": mfa_required, back to
 * the passkey step. "unsure": no clear answer (no answer, a timeout or a server error): the change may have gone
 * through, so the screen reads again and says so, and never sends it again by itself. "refused": the API's own words.
 */
/** What the screens share: the administrator, the passkey enforcement state the shell read, and `recheck`. */
export type Ctx = {
  admin: string;
  enforcement: string; // "active": the API asks for passkey approvals; anything else: it does not yet
  credentials?: CredentialsContainer;
  recheck: () => void;
};

/** A failed READ (nothing was changed): the API's own words for a refusal, else a plain "try again". */
export function readProblem(r: ApiResult<unknown>): string | null {
  if (r.ok) return null;
  const o = outcomeOf(r);
  return o.kind === "refused" ? o.text : "Could not be loaded. Try again.";
}

export type Outcome =
  | { kind: "done" }
  | { kind: "signedOut" }
  | { kind: "passkey" }
  | { kind: "unsure"; text: string }
  | { kind: "refused"; text: string };

/** 503s with which the API says that nothing was changed: a refusal, not an unclear answer. */
const NOTHING_CHANGED = new Set(["payments_unavailable", "sessions_busy", "change_busy"]);

export function outcomeOf(r: ApiResult<unknown>): Outcome {
  if (r.ok) return { kind: "done" };
  const e = r.error;
  if (e.kind === "unauthorized") return { kind: "signedOut" };
  if (e.kind === "http" && e.reason === "mfa_required") return { kind: "passkey" };
  if (e.kind === "http" && (e.status < 500 || NOTHING_CHANGED.has(e.code ?? "")))
    return { kind: "refused", text: e.error };
  return {
    kind: "unsure",
    text:
      (e.kind === "http" ? `${e.error} ` : "") +
      "HyperChat could not confirm this change. It may have gone through: the details below were read again. Check them before trying again.",
  };
}

// ── Creators and onboarding (phase 5c): backend/app/admin/repository.py _CREATOR_COLS, admin_reads.py, onboarding ──
export type Creator = {
  id: string;
  slug: string;
  name: string;
  status: string; // pending, active, suspended, rejected
  razorpay_account: string;
  pusher_group: number;
  order_prefix: string;
  brand_color: string | null;
  text_approval_required: boolean;
  voice_approval_required: boolean;
  media_approval_required: boolean;
  claimed: boolean; // has an owner (whose id is never returned here)
  created_at: string;
};
export type Classification = "real" | "test";
/** The list's own rows: the mark for the public figures (0110), null when nobody classified the creator yet. */
export type ListedCreator = Creator & { classification: Classification | null };
/** creator_donation_block (migration 0023): null when the creator can take new donations. */
export type DonationBlock = string | null;
export type Changed = { creator: Creator; donation_block?: DonationBlock };
export type Transferred = Changed & {
  changed: boolean;
  previous_owner_id: string | null;
  sessions_revoked: number;
  old_owner_unlinked: boolean;
  active_obs_tokens: number | null;
};
export type Condition = { condition: string; state: string; detail: string | null; blocking: boolean };
export type OnboardingEntry = {
  streamer_id: string;
  slug: string;
  status: string;
  track: string;
  qualifies_for_auto_activation: boolean;
  conditions: Condition[];
  ready_for_activation: boolean;
  signup_id: string | null;
  invite_delivery: { status: string | null; auto_attempts: number; last_failure: string | null } | null;
};
export type AutoActivation = {
  enabled: boolean;
  changed_at: string | null;
  changed_by: string | null;
  approval_reference: string | null;
  total: number;
  activations: {
    streamer_id: string;
    slug: string;
    status: string;
    created_at: string;
    pan_status: string;
    payout_hold: boolean;
  }[];
};
export type NewCreator = { slug: string; name: string; brand_color?: string; order_prefix?: string };

const creator = (id: string) => ({ params: { streamer_id: id } });
const page = (offset: number, more: Record<string, string> = {}) => ({
  query: { limit: "50", offset: String(offset), ...more },
});

/** The database waits up to 15 s for a lock (roles.sql), then the API says that nothing was changed. */
const LOCK_WAIT_MS = 20_000;

export const creators = {
  /** Step-up creator.fee_rate.set, asked for even while enforcement is draft. Prospective only. */
  setFeeRate: async (id: string, body: import("./fee").FeeBody, grant: string | null) =>
    cast<{ rate_id: number; streamer_id: string; fee_bp: number; effective_from: string | null }>(
      await adminApi.post("/api/v1/admin/ledger/creators/{streamer_id}/fee-rates", body, {
        params: { streamer_id: id },
        init: grantHeaders(grant),
      }),
    ),
  list: async (q: string, status: string, offset: number, classification = "") =>
    cast<{ total: number; creators: ListedCreator[] }>(
      await adminApi.get(
        "/api/v1/admin/creators",
        page(offset, {
          ...(q ? { q } : {}),
          ...(status ? { status } : {}),
          ...(classification ? { classification } : {}),
        }),
      ),
    ),
  classify: async (
    body: { creator_ids: string[]; classification: Classification; reason: string },
    grant: string | null,
  ) =>
    cast<{ classification: Classification; creator_ids: string[] }>(
      await adminApi.post("/api/v1/admin/creators/classification", body, { init: grantHeaders(grant) }),
    ),
  create: async (body: NewCreator, grant: string | null) =>
    cast<{ creator: Creator }>(
      await adminApi.post(
        "/api/v1/admin/creators",
        { razorpay_account: "primary", ...body },
        {
          init: grantHeaders(grant),
          timeoutMs: LOCK_WAIT_MS,
        },
      ),
    ),
  status: async (
    id: string,
    action: "activate" | "suspend" | "reactivate",
    body: { expected_status: "pending" | "active" | "suspended"; reason: string | null },
    grant: string | null,
  ) =>
    cast<Changed>(
      await adminApi.post(
        `/api/v1/admin/creators/{streamer_id}/${action}` as "/api/v1/admin/creators/{streamer_id}/activate",
        body,
        {
          ...creator(id),
          init: grantHeaders(grant),
          timeoutMs: LOCK_WAIT_MS,
        },
      ),
    ),
  /** The owner's own route: for an administrator it needs a passkey for exactly the old and the new name. */
  rename: async (slug: string, name: string, grant: string | null) =>
    cast<components["schemas"]["DisplayNameResult"]>(
      await adminApi.put(
        "/api/v1/dashboard/streamers/{streamer}/name",
        { name },
        { params: { streamer: slug }, init: grantHeaders(grant) },
      ),
    ),
  assignOwner: async (id: string, user_id: string, grant: string | null) =>
    cast<Changed>(
      await adminApi.post(
        "/api/v1/admin/creators/{streamer_id}/owner",
        { user_id },
        {
          ...creator(id),
          init: grantHeaders(grant),
          timeoutMs: LOCK_WAIT_MS,
        },
      ),
    ),
  transferOwner: async (
    id: string,
    body: { user_id: string; expected_owner_id: string },
    grant: string | null,
  ) =>
    cast<Transferred>(
      await adminApi.post("/api/v1/admin/creators/{streamer_id}/owner/transfer", body, {
        ...creator(id),
        init: grantHeaders(grant),
        timeoutMs: LOCK_WAIT_MS,
      }),
    ),
  soundboard: async (id: string, enabled: boolean, grant: string | null) =>
    cast<{ creator_id: string; soundboard_enabled: boolean; changed: boolean }>(
      await adminApi.put(
        "/api/v1/admin/creators/{streamer_id}/soundboard",
        { enabled },
        {
          ...creator(id),
          init: grantHeaders(grant),
          timeoutMs: LOCK_WAIT_MS,
        },
      ),
    ),
  onboarding: async (status: string, blockedBy: string, offset: number) =>
    cast<{ total: number; creators: OnboardingEntry[] }>(
      await adminApi.get(
        "/api/v1/admin/onboarding",
        page(offset, { ...(status ? { status } : {}), ...(blockedBy ? { blocked_by: blockedBy } : {}) }),
      ),
    ),
  autoActivation: async (offset: number) =>
    cast<AutoActivation>(await adminApi.get("/api/v1/admin/onboarding/auto-activation", page(offset))),
};

// ── Users (phase 5d): backend/app/admin/repository.py _ADMIN_USER_COLS, service.py ──
export type AdminUser = {
  id: string;
  email: string;
  username: string | null;
  role: string; // streamer, admin, user
  streamer_id: string | null;
  is_active: boolean;
  has_password: boolean;
  locked: boolean;
  last_login_at: string | null;
  created_at: string;
};
/** One account read by its id: only what identifies it. */
export type Account = Pick<AdminUser, "id" | "email" | "role" | "is_active">;
export type Role = "streamer" | "admin" | "user";
export type UserPatch = { role?: Role; is_active?: boolean; streamer_id?: string | null };

const user = (id: string) => ({ params: { user_id: id } });

export const users = {
  list: async (q: string, role: string, active: string, offset: number) =>
    cast<{ total: number; users: AdminUser[] }>(
      await adminApi.get(
        "/api/v1/admin/users",
        page(offset, { ...(q ? { q } : {}), ...(role ? { role } : {}), ...(active ? { active } : {}) }),
      ),
    ),
  one: async (id: string) =>
    cast<{ user: Account }>(await adminApi.get("/api/v1/admin/users/{user_id}", user(id))),
  change: async (id: string, patch: UserPatch, grant: string | null) =>
    cast<{ user: AdminUser; changed: string[]; sessions_revoked: number }>(
      await adminApi.patch("/api/v1/admin/users/{user_id}", patch, {
        ...user(id),
        init: grantHeaders(grant),
        timeoutMs: LOCK_WAIT_MS,
      }),
    ),
  email: async (id: string, email: string, grant: string | null) =>
    cast<{
      user: AdminUser;
      changed: boolean;
      sessions_revoked: number;
      reset_tokens_burned: number;
      identities_removed: number;
    }>(
      await adminApi.put(
        "/api/v1/admin/users/{user_id}/email",
        { email },
        { ...user(id), init: grantHeaders(grant), timeoutMs: LOCK_WAIT_MS },
      ),
    ),
  revokeSessions: async (id: string) =>
    cast<{ sessions_revoked: number }>(
      await adminApi.post("/api/v1/admin/users/{user_id}/sessions/revoke", undefined, {
        ...user(id),
        timeoutMs: LOCK_WAIT_MS,
      }),
    ),
};

// ── KYC (phase 5e): backend/app/routers/kyc.py, app/kyc/enforcement.py and service.py. Statuses and labels only:
// the API returns no document number, PAN, name, date of birth or provider payload. ──
export type Block = string | null; // not_found, not_active, restricted, no_owner, kyc_required; null: eligible
export type CreatorKyc = {
  streamer_id: string;
  streamer_slug: string;
  status: string;
  kyc_track: string;
  owner_id: string | null;
  owner_is_baseline: boolean;
  owner_active: boolean;
  owner_kyc_approved: boolean;
  open_restrictions: number;
  grace_expires_at: string | null;
  block_now: Block;
  block_when_active: Block;
  block_when_closed: Block;
  restrictions: {
    id: string;
    reason: string;
    note: string | null;
    created_at: string;
    lifted_at: string | null;
    lift_note: string | null;
  }[];
  grace_grants: {
    id: string;
    granted_at: string;
    expires_at: string;
    granted_by: string;
    reason: string;
    revoked_at: string | null;
    revoke_reason: string | null;
  }[];
};
export type UserKyc = {
  approved: boolean;
  state: string;
  provider_status: string | null;
  updated_at: string | null;
  pan_status: string;
  payout_hold: { held: boolean; reason: string | null; since: string | null };
  sessions: {
    session_id: string;
    provider_status: string;
    approved_at: string | null;
    created_at: string;
    check_statuses: Record<string, unknown>;
  }[];
  events: {
    action: string;
    from_status: string | null;
    to_status: string | null;
    source: string;
    created_at: string;
  }[];
  refresh?: string;
};
export type Enforcement = {
  enforcement: {
    state: string; // draft, active, closed
    generation: number;
    grace_max_days: number;
    activated_at: string | null;
    closed_at: string | null;
  };
  open_grace_grants: number;
  open_restrictions: number;
  witness: { configured: boolean; problem: string | null };
  new_donations_fail_closed: boolean;
};
export type EnforcementEvent = {
  action: string;
  streamer_id: string | null;
  operator: string | null;
  detail: unknown;
  created_at: string;
};
export type EnforcementPreview = {
  summary: {
    creators: number;
    eligible_now: number;
    eligible_when_active: number;
    eligible_when_closed: number;
    would_lose_new_donations_when_active: number;
    grace_candidates: number;
    without_owner: number;
    owner_changed: number;
  };
  creators: { streamer_id: string; streamer_slug: string; block_now: Block; block_when_active: Block }[];
};

/** 0082: two creator owners sharing a PAN fingerprint; the API gives no PAN and no digest. */
export type IdentityCase = {
  case_id: string;
  opened_at: string;
  user_low: string;
  email_low: string;
  creators_low: string[];
  user_high: string;
  email_high: string;
  creators_high: string[];
  decision: string | null; // same_person, different_people; null while open
  reason: string | null;
  reviewer_user_id: string | null;
  resolved_at: string | null;
};
export const identityMatches = {
  list: async () => cast<{ cases: IdentityCase[] }>(await adminApi.get("/api/v1/admin/kyc/identity-matches")),
  /** Step-up kyc.identity_match.resolve, asked for even while enforcement is draft. */
  resolve: async (id: string, body: { decision: string; reason: string }, grant: string | null) =>
    cast<{ result?: string }>(
      await adminApi.post("/api/v1/admin/kyc/identity-matches/{case_id}/resolve", body, {
        params: { case_id: id },
        init: grantHeaders(grant),
      }),
    ),
};

export const kyc = {
  creator: async (id: string) =>
    cast<CreatorKyc>(await adminApi.get("/api/v1/admin/creators/{streamer_id}/kyc", creator(id))),
  restrict: async (id: string, body: { reason: string; note: string | null }) =>
    cast<CreatorKyc>(
      await adminApi.post("/api/v1/admin/creators/{streamer_id}/kyc/restrictions", body, creator(id)),
    ),
  revokeGrace: async (id: string, reason: string) =>
    cast<CreatorKyc & { revoked: number }>(
      await adminApi.post("/api/v1/admin/creators/{streamer_id}/kyc/grace/revoke", { reason }, creator(id)),
    ),
  user: async (id: string) =>
    cast<UserKyc>(await adminApi.get("/api/v1/admin/users/{user_id}/kyc", user(id))),
  refresh: async (id: string) =>
    cast<UserKyc>(await adminApi.post("/api/v1/admin/users/{user_id}/kyc/refresh", undefined, user(id))),
  clearHold: async (id: string, reason: string, grant: string | null) =>
    cast<UserKyc>(
      await adminApi.post(
        "/api/v1/admin/users/{user_id}/kyc/payout-hold/clear",
        { reason },
        {
          ...user(id),
          init: grantHeaders(grant),
        },
      ),
    ),
  enforcement: async () => cast<Enforcement>(await adminApi.get("/api/v1/admin/kyc/enforcement")),
  events: async (offset: number) =>
    cast<{ events: EnforcementEvent[] }>(
      await adminApi.get("/api/v1/admin/kyc/enforcement/events", {
        query: { limit: "50", offset: String(offset) },
      }),
    ),
  preview: async () => cast<EnforcementPreview>(await adminApi.get("/api/v1/admin/kyc/enforcement/preview")),
};

// ── Operations and payments (phase 5f): admin_reads.py, admin.py, alerts.py, payments/integrity.py. All read only,
// except recording how a captured payment without a donation was settled (it never moves money). ──
export type AdminDonation = {
  donation_id: string;
  streamer_slug: string;
  donor_name: string;
  amount: number;
  currency: string;
  amount_inr: number;
  net_inr: number;
  message: string | null;
  message_visible: boolean;
  has_voice: boolean;
  has_hypersound: boolean;
  has_media: boolean;
  /** Only "stored" or null; an API from before has_* sends them without it. */
  voice_message_url?: string | null;
  hypersound_url?: string | null;
  media_url?: string | null;
  ai_kind: string | null;
  moderation_status: string;
  reversal_flag: string | null;
  created_at: string;
};
export type Job = {
  id: string;
  kind: string;
  status: string;
  attempts: number;
  max_attempts: number;
  last_error: string | null;
  created_at: string;
  completed_at: string | null;
};
export type SystemAlert = {
  id: string;
  source: string;
  severity: string;
  code: string;
  kind: string;
  /** Entity ids and codes (alerts.py: never an address), plus delivery_* bookkeeping. */
  context: Record<string, unknown> | null;
  created_at: string;
  notified_at: string | null;
  delivery: DeliveryStatus;
};
/** Where the Discord message of an alert stands, decided by the database (migration 0107); never recomputed here. */
export type DeliveryStatus = {
  status:
    "pending_delivery" | "scheduled_retry" | "delivered" | "manual_resolution_required" | "manually_resolved";
  attempts: number;
  next_attempt_at: string | null;
  last_error: string | null;
  ended_because: string | null;
  resolved_at: string | null;
  resolved_by: string | null;
  resolved_reason: string | null;
};
/** Counts and times only (GET /api/v1/admin/alert-delivery). */
export type AlertDelivery = {
  failing_since: string | null;
  last_error: string | null;
  last_success_at: string | null;
  last_active_at: string | null;
  waiting: number;
  waiting_critical: number;
  oldest_waiting_at: string | null;
  needs_manual_resolution: number;
  expired: number;
  given_up_before_upgrade: number;
  acknowledged: number;
  /** Every critical alert nothing will send any more and nobody resolved (also one 0054 gave up on). */
  critical_unsendable: number;
};
/** One stored activation or Partner application email (0112): ids, codes and times, never an address. */
export type EmailDelivery = {
  id: string;
  kind: "creator_activated" | "application_received" | "application_decided";
  subject_id: string;
  slug: string | null;
  status_shown: string;
  state: "waiting" | "sending" | "sent" | "superseded" | "failed" | "expired" | "unknown";
  tries: number;
  reason: string | null;
  as_of: string;
  next_try_at: string | null;
  finished_at: string | null;
};
export type EmailDeliveries = {
  total: number;
  attention: { failed: number; expired: number; unknown: number };
  deliveries: EmailDelivery[];
};
export type Capture = {
  id: string;
  created_at: string;
  code: string;
  payment_id: string;
  provider: string;
  order_id: string | null; // null here and below: not known
  account: string | null;
  amount_paise: number | null;
  currency: string | null;
  imported_donation_id: string | null;
  refunded_paise: number; // signed refunds only; 0: none on record
};
export type Integrity = {
  total: number;
  attention: number;
  needs_attention: boolean;
  items: {
    provider_ref: string;
    kind: string;
    status: string;
    streamer_slug: string | null;
    amount_paise: number | null;
    currency: string | null;
    attention: boolean;
    received_at: string;
  }[];
  accounting: { counts: Record<string, number> };
  refund_snapshots: {
    counts: Record<string, number>; // missing_refund_evidence, pending_refunds, snapshot_behind, consistent, no_snapshot
  };
  captured_without_donation: Capture[];
};
export type PaymentHealth = {
  account: string;
  configured: boolean;
  mode: string;
  status: string;
  checked_at: string;
};
/** Runs of spaces as one: how the API keeps these texts, so what is approved is what is sent. */
export const oneLine = (text: string) => text.trim().replace(/\s+/g, " ");

export type AuditEvent = components["schemas"]["AuditEvent"];
export type AuditPage = { events: AuditEvent[]; total: number; accounts_since: string };
export type AuditFilters = { area: string; subject: string; from: string; to: string };
export type Resolution = { reason: "refunded" | "not_charged" | "duplicate"; refund_id?: string };

/** B5 (0089): one row of the refund queue (a duplicate capture on a paid donation intent), oldest alert first. */
export type RefundRow = {
  alert_id: string;
  alerted_at: string;
  provider: string;
  account: string | null; // the provider account (0134)
  payment_id: string;
  order_id: string | null;
  donation_id: string | null;
  captured_paise: number | null; // both come from the alert's context, which carries them only when the event did
  currency: string | null;
  state: "queued" | "operator_confirmed" | "refund_partial" | "refunded" | "resolved";
  refunded_paise: number | null;
  evidence_overdue: boolean;
  operator_confirmed_at: string | null;
  operator_confirmed_by: string | null;
  refund_reference: string | null;
  operator_reason: string | null;
  resolved_at: string | null;
  resolved_reason: string | null;
  resolved_by: string | null;
  resolved_refund_id: string | null;
};
export type RefundView =
  "open" | "queued" | "operator_confirmed" | "refund_partial" | "refunded" | "resolved" | "all";

export const ops = {
  donations: async (streamer: string, cursor: string | null) =>
    cast<{ donations: AdminDonation[]; next_cursor: string | null; has_more: boolean }>(
      await adminApi.get("/api/v1/admin/donations", {
        query: { limit: "50", ...(streamer ? { streamer } : {}), ...(cursor ? { cursor } : {}) },
      }),
    ),
  jobs: async (status: string, kind: string, offset: number) =>
    cast<{ jobs: Job[] }>(
      await adminApi.get("/api/v1/admin/jobs", {
        query: { status, limit: "50", offset: String(offset), ...(kind ? { kind } : {}) },
      }),
    ),
  alerts: async (kind: string, offset: number) =>
    cast<{ alerts: SystemAlert[] }>(
      await adminApi.get("/api/v1/admin/alerts", {
        query: { limit: "50", offset: String(offset), ...(kind ? { kind } : {}) },
      }),
    ),
  alertDelivery: async () => cast<AlertDelivery>(await adminApi.get("/api/v1/admin/alert-delivery")),
  emails: async (state: string, offset: number) =>
    cast<EmailDeliveries>(
      await adminApi.get("/api/v1/admin/email-deliveries", {
        query: { limit: "50", offset: String(offset), ...(state ? { state } : {}) },
      }),
    ),
  audit: async (f: AuditFilters, offset: number) =>
    cast<AuditPage>(
      await adminApi.get("/api/v1/admin/audit", {
        query: {
          limit: "50",
          offset: String(offset),
          ...(f.area ? { area: f.area } : {}),
          ...(f.subject ? { subject_id: f.subject } : {}),
          ...(f.from ? { date_from: f.from } : {}),
          ...(f.to ? { date_to: f.to } : {}),
        },
      }),
    ),
  health: async () => cast<PaymentHealth>(await adminApi.get("/api/v1/admin/payments/health")),
  integrity: async () => cast<Integrity>(await adminApi.get("/api/v1/admin/payments/integrity")),
  captures: async () =>
    cast<{ captured_without_donation: Capture[] }>(
      await adminApi.get("/api/v1/admin/payments/captured-without-donation"),
    ),
  refundQueue: async (state: RefundView, offset: number) =>
    cast<{ state: string; limit: number; offset: number; refunds: RefundRow[] }>(
      await adminApi.get("/api/v1/admin/payments/refund-queue", {
        query: { state, limit: "50", offset: String(offset) },
      }),
    ),
  /** Records a refund made (Razorpay) or asked of the partner (Stripe); never refunds. Not a step-up action. */
  confirmRefund: async (
    paymentId: string,
    body: { reason: string; reference: string },
    grant: string | null,
  ) =>
    cast<{
      payment_id: string;
      state: string;
      confirmation_id: string;
      confirmed_at: string;
      confirmed_by: string;
      reference: string;
    }>(
      await adminApi.post("/api/v1/admin/payments/refund-queue/{payment_id}/confirm", body, {
        params: { payment_id: paymentId },
        init: grantHeaders(grant),
      }),
    ),
  resolve: async (paymentId: string, body: Resolution, grant: string | null) =>
    cast<{ payment_id: string; reason: string; refund_id: string | null; resolved_at: string }>(
      await adminApi.post("/api/v1/admin/payments/captured-without-donation/{payment_id}/resolve", body, {
        params: { payment_id: paymentId },
        init: grantHeaders(grant),
      }),
    ),
};

// ── Partners and agencies (phase 5g): routers/partners.py, agency.py, agency_portal.py, agency_invitations.py ──
export type PartnerKey = {
  id: string;
  partner_slug: string;
  key_prefix: string;
  revoked: boolean;
  last_used_at: string | null;
  created_at: string;
};
export type AgencyApplication = {
  id: string;
  organization_name: string;
  organization_type: string;
  country_code: string;
  representative_name: string;
  contact_email: string;
  website: string | null;
  social_links: string[];
  description: string;
  created_at: string;
  review_status: string; // submitted, approved, rejected
  rejection_reason: string | null;
  agency_id: string | null;
};
export type AgencyApplicationDetail = {
  application: AgencyApplication;
  events: { action: string; note: string | null; created_at: string }[];
  agency: { id: string; name: string; status: string } | null;
};
export type Agency = {
  id: string;
  name: string;
  country_code: string;
  status: string; // active, suspended, closed
  classification: "real" | "test" | null; // null: nobody marked it yet; public statistics count only "real"
  created_at: string;
  contact_email: string;
  owner_account_id: string | null;
  owner_last_login_at: string | null;
  owner_invite: string | null; // pending, accepted, revoked, expired
};
/** One held commission (0113). `refusal` is null when an administrator may release it. */
export type HeldCommission = {
  donation_id: string;
  affiliation_id: string;
  creator_name: string;
  currency: string;
  net_minor: number;
  posted_at: string;
  ended_at: string | null;
  refusal: string | null;
};
export type CommissionRelease = {
  donations: string[];
  net_minor: number;
  currency: string;
  digest: string;
  reason: string;
};
export type Affiliation = {
  id: string;
  agency_id: string;
  agency_name: string;
  applicant_name: string;
  applicant_email: string;
  state: string; // needs_admin_review, pending_identity, active, refused, terminated
  match_result: string;
  created_at: string;
  decided_at: string | null;
  /** 0104: set once the partnership is effective. Never an identity verdict: no route returns one. */
  activated_at?: string | null;
};
export type AffiliationDetail = {
  affiliation: Affiliation;
  events: { action: string; note: string | null; created_at: string }[];
};
/**
 * Commission rates as main returns them. Deliberately NOT read: above_domestic_break_even (PR #316 replaces it with
 * fee, cost, break-even and margin fields); neither version is built on here.
 */
export type CommissionRates = {
  rates: {
    id: string;
    rate_bp: number;
    previous_rate_bp: number | null;
    effective_from: string;
    set_by: string;
    reason: string;
    created_at: string;
  }[];
  ceiling_bp: number | null;
};

export type CloseCause = "agency_request" | "admin_decision" | "for_cause";
export type EndCause = CloseCause | "creator_request";
const agencyId = (id: string) => ({ params: { agency_id: id } });

/** 0080/0081: suspension and the margins of one agency. Admin only. */
export type MarginWarning = {
  agency_id?: string; // on the all-agencies list
  affiliation_id: string;
  warning: string;
  rate_bp: number | null;
  fee_bp: number | null;
  cost_bp: number | null;
  margin_bp: number | null;
};
export type AgencyMarginRow = {
  affiliation_id: string;
  currency: string;
  donations: number;
  cost_unknown: number;
  gross_minor: number;
  platform_minor: number;
  commission_minor: number;
  commission_held_minor: number;
  cost_minor: number;
  margin_minor: number;
};
const agencyPath = (id: string) => ({ params: { agency_id: id } });
/** 0119: what the agency's owner sees, and which fields changed when (never a value). */
export type AgencyProfile = {
  profile: {
    website: string | null;
    social_links: string[];
    description: string;
    contact: { name: string; email: string; phone: string | null };
    logo: { url: string; width: number; height: number; expires_in: number } | null;
    updated_at: string;
  };
  changes: { at: string; fields: string[] }[];
};
export const agencyDetail = {
  profile: async (id: string) =>
    cast<AgencyProfile>(await adminApi.get("/api/v1/admin/agencies/{agency_id}/profile", agencyPath(id))),
  /** The logo as a data: URL. */
  logo: async (id: string) =>
    cast<string>(
      await adminApi.get("/api/v1/admin/agencies/{agency_id}/logo", { ...agencyPath(id), picture: true }),
    ),
  suspend: async (id: string, body: { cause: string; note: string }, grant: string | null) =>
    cast<{ agency: Agency }>(
      await adminApi.post("/api/v1/admin/agencies/{agency_id}/suspend", body as never, {
        ...agencyPath(id),
        init: grantHeaders(grant),
      }),
    ),
  reinstate: async (id: string, body: { note: string }, grant: string | null) =>
    cast<{ agency: Agency }>(
      await adminApi.post("/api/v1/admin/agencies/{agency_id}/reinstate", body, {
        ...agencyPath(id),
        init: grantHeaders(grant),
      }),
    ),
  margins: async (id: string) =>
    cast<{
      partnerships: AgencyMarginRow[];
      warnings: MarginWarning[];
      summary: { inr_total: { net_margin_paise: number; loss_paise: number } };
    }>(await adminApi.get("/api/v1/admin/agencies/{agency_id}/margins", agencyPath(id))),
  warnings: async () =>
    cast<{ warnings: MarginWarning[] }>(
      await adminApi.get("/api/v1/admin/agency-affiliations/margin-warnings"),
    ),
};

/** 0120: one side's request to end a partnership. The requester never sees `decision_note`. */
export type TerminationRequest = {
  id: string;
  affiliation_id: string;
  side: "agency" | "creator";
  state: string; // open, withdrawn, approved, refused, closed
  reason: string | null;
  created_at: string;
  closed_at: string | null;
  decision_note: string | null;
  agency_name: string;
  applicant_name: string;
  affiliation_state: string;
};
export const terminationRequests = {
  list: async (state: string, offset: number) =>
    cast<{ requests: TerminationRequest[] }>(
      await adminApi.get("/api/v1/admin/agency-termination-requests", page(offset, { state })),
    ),
  approve: async (id: string, note: string, grant: string | null) =>
    cast<{ request: TerminationRequest }>(
      await adminApi.post(
        "/api/v1/admin/agency-termination-requests/{request_id}/approve",
        { note },
        { params: { request_id: id }, init: grantHeaders(grant) },
      ),
    ),
  refuse: async (id: string, note: string, grant: string | null) =>
    cast<{ request: TerminationRequest }>(
      await adminApi.post(
        "/api/v1/admin/agency-termination-requests/{request_id}/refuse",
        { note },
        { params: { request_id: id }, init: grantHeaders(grant) },
      ),
    ),
};

export const partners = {
  keys: async () => cast<{ keys: PartnerKey[] }>(await adminApi.get("/api/v1/admin/partner-keys")),
  createKey: async (partner_slug: string, grant: string | null) =>
    cast<{ api_key: string; key: PartnerKey }>(
      await adminApi.post("/api/v1/admin/partner-keys", { partner_slug }, { init: grantHeaders(grant) }),
    ),
  revokeKey: async (id: string) =>
    cast<{ key: PartnerKey; changed: boolean }>(
      await adminApi.post("/api/v1/admin/partner-keys/{key_id}/revoke", undefined, {
        params: { key_id: id },
      }),
    ),
  applications: async (status: string, offset: number) =>
    cast<{ applications: AgencyApplication[]; total: number }>(
      await adminApi.get("/api/v1/admin/agency-applications", page(offset, { status })),
    ),
  application: async (id: string) =>
    cast<AgencyApplicationDetail>(
      await adminApi.get("/api/v1/admin/agency-applications/{application_id}", {
        params: { application_id: id },
      }),
    ),
  approve: async (id: string, grant: string | null) =>
    cast<AgencyApplicationDetail>(
      await adminApi.post("/api/v1/admin/agency-applications/{application_id}/approve", undefined, {
        params: { application_id: id },
        init: grantHeaders(grant),
      }),
    ),
  reject: async (id: string, reason: string, grant: string | null) =>
    cast<AgencyApplicationDetail>(
      await adminApi.post(
        "/api/v1/admin/agency-applications/{application_id}/reject",
        { reason },
        {
          params: { application_id: id },
          init: grantHeaders(grant),
        },
      ),
    ),
  agencies: async (offset: number) =>
    cast<{ agencies: Agency[] }>(await adminApi.get("/api/v1/admin/agencies", page(offset))),
  /** Every agency (the invoice screens need all names): pages of 200, the route's maximum, until a short one. */
  allAgencies: async (): Promise<ApiResult<{ agencies: Agency[] }>> => {
    const all: Agency[] = [];
    for (let offset = 0; ; offset += 200) {
      const r = cast<{ agencies: Agency[] }>(
        await adminApi.get("/api/v1/admin/agencies", { query: { limit: "200", offset: String(offset) } }),
      );
      if (!r.ok) return r;
      all.push(...r.data.agencies);
      if (r.data.agencies.length < 200) return { ...r, data: { agencies: all } };
    }
  },
  ownerInvite: async (id: string, grant: string | null) =>
    cast<{ invite_id: string; expires_at: string; replaced: number; accept_url?: string }>(
      await adminApi.post("/api/v1/admin/agencies/{agency_id}/owner-invite", undefined, {
        ...agencyId(id),
        init: grantHeaders(grant),
      }),
    ),
  held: async (id: string) =>
    cast<{ held: HeldCommission[] }>(
      await adminApi.get("/api/v1/admin/agencies/{agency_id}/held-commission", agencyId(id)),
    ),
  release: async (id: string, body: CommissionRelease, grant: string | null) =>
    cast<{ release_id: string; count: number; net_minor: number; currency: string }>(
      await adminApi.post("/api/v1/admin/agencies/{agency_id}/held-commission/release", body, {
        ...agencyId(id),
        init: grantHeaders(grant),
      }),
    ),
  close: async (id: string, body: { cause: CloseCause; note: string }, grant: string | null) =>
    cast<{ agency: Agency }>(
      await adminApi.post("/api/v1/admin/agencies/{agency_id}/close", body, {
        ...agencyId(id),
        init: grantHeaders(grant),
      }),
    ),
  classify: async (
    id: string,
    body: { classification: "real" | "test"; reason: string },
    grant: string | null,
  ) =>
    cast<{ agency: Agency }>(
      await adminApi.post("/api/v1/admin/agencies/{agency_id}/classification", body, {
        ...agencyId(id),
        init: grantHeaders(grant),
      }),
    ),
  affiliations: async (state: string, offset: number) =>
    cast<{ affiliations: Affiliation[] }>(
      await adminApi.get("/api/v1/admin/agency-affiliations", page(offset, { state })),
    ),
  affiliation: async (id: string) =>
    cast<AffiliationDetail>(
      await adminApi.get("/api/v1/admin/agency-affiliations/{affiliation_id}", {
        params: { affiliation_id: id },
      }),
    ),
  resolve: async (id: string, body: { decision: "clear" | "refuse"; note: string }, grant: string | null) =>
    cast<AffiliationDetail>(
      await adminApi.post("/api/v1/admin/agency-affiliations/{affiliation_id}/resolve", body, {
        params: { affiliation_id: id },
        init: grantHeaders(grant),
      }),
    ),
  /** G7 (0104): pending_identity -> active. The API refuses (409) while the identity check is unavailable. */
  activate: async (id: string, grant: string | null) =>
    cast<AffiliationDetail>(
      await adminApi.post("/api/v1/admin/agency-affiliations/{affiliation_id}/activate", undefined, {
        params: { affiliation_id: id },
        init: grantHeaders(grant),
      }),
    ),
  verification: async (id: string) =>
    cast<VerificationRead>(
      await adminApi.get("/api/v1/admin/agencies/{agency_id}/verification", agencyId(id)),
    ),
  recordVerification: async (id: string, body: VerificationBody, grant: string | null) =>
    cast<VerificationRead>(
      await adminApi.post("/api/v1/admin/agencies/{agency_id}/verification", body, {
        ...agencyId(id),
        init: grantHeaders(grant),
      }),
    ),
  terminate: async (id: string, body: { cause: EndCause; note: string | null }, grant: string | null) =>
    cast<AffiliationDetail>(
      await adminApi.post("/api/v1/admin/agency-affiliations/{affiliation_id}/terminate", body, {
        params: { affiliation_id: id },
        init: grantHeaders(grant),
      }),
    ),
  rates: async (id: string) =>
    cast<CommissionRates>(
      await adminApi.get("/api/v1/admin/agency-affiliations/{affiliation_id}/commission-rates", {
        params: { affiliation_id: id },
      }),
    ),
  setRate: async (
    id: string,
    body: { rate_bp: number; effective_from: string; reason: string },
    grant: string | null,
  ) =>
    cast<CommissionRates>(
      await adminApi.post("/api/v1/admin/agency-affiliations/{affiliation_id}/commission-rates", body, {
        params: { affiliation_id: id },
        init: grantHeaders(grant),
      }),
    ),
};

// ── Agency invoices (phase 5h): routers/agency_invoices.py, migration 0074. An approved invoice is a reviewed claim,
// never a payment: nothing here pays an agency (no paid state, no payout). Amounts are integer minor units. ──
export type AgencyInvoice = {
  id: string;
  currency: string;
  amount_minor: number;
  invoice_number: string;
  invoice_date: string;
  state: string; // submitted, under_review, approved, paid, rejected, invalidated
  document_state: string; // quarantined, clean, rejected
  decision_reason: string | null;
  decided_at: string | null;
  created_at: string;
  agency_id: string;
  legal_name: string;
  tax_id: string | null;
  billing_address: string;
  scan: { outcome: string; reason: string | null; uri: boolean; attempts: number } | null;
  /** 0106: the live payment of a paid invoice (made by hand, outside HyperChat), else null. */
  payment?: PaymentRecord | null;
  /** 0106: the newest voided payment not yet corrected, else null. The next record of the invoice must correct it. */
  voided_payment?: (PaymentRecord & { id: string }) | null;
  /** The owner's clearance for one transfer, and the newest reported transfer. */
  clearance?: {
    valid_from: string;
    valid_until: string;
    ends_at: string;
    end: string | null;
    bank_remark: string;
  } | null;
  exception?: { id: string; authorization: string; failed_checks: string[]; outcome: string | null } | null;
};
export type ClearanceCheck = {
  result: string;
  sign: {
    invoice_number: string;
    agency: string;
    amount_minor: number;
    currency: string;
    payee_verification: string | null;
  };
  clearance?: { valid_from: string; valid_until: string; ends_at: string; bank_remark: string } | null;
};
export type TransferException = {
  id: string;
  invoice_id: string;
  agency_id: string;
  currency: string;
  amount_minor: number;
  reference: string;
  paid_on: string;
  transferred_at: number | null;
  documents: { kind: string; sha256: string; name: string }[];
  authorization: string;
  failed_checks: string[];
  other_invoice_ids: string[];
  corrects: string | null;
  corrected_by: string | null;
  payment_id: string | null;
  reason: string | null;
  actor_user_id: string;
  recorded_at: string;
  resolution: { outcome: string; reason: string | null } | null;
};
type Documents = { kind: DocumentKind; sha256: string; name: string }[];
export type ReportBody = {
  currency: string;
  amount_minor: number;
  paid_on: string;
  transferred_at: number | null;
  reference: string;
  reason: string;
  documents: Documents;
  corrects?: string;
};
export type PaymentRecord = { paid_on: string; method: string; reference: string };
export type PaymentBody = {
  paid_on: string;
  method: "bank_transfer" | "wire" | "other";
  reference: string;
  note: string | null;
  transferred_at: number | null;
  documents: Documents;
};
export type InvoiceBalance = {
  balance: {
    currency: string;
    eligible_minor: number;
    reserved_minor: number;
    available_minor: number;
    threshold_minor: number | null;
    paid_minor?: number;
  }[];
  thresholds: {
    id: string;
    currency: string;
    minimum_minor: number;
    previous_minor: number | null;
    set_by: string;
    reason: string;
    created_at: string;
  }[];
};
export type Decision = "review" | "approve" | "reject" | "invalidate";

/** 0104: an agency's payee verification, masked details only (the evidence is never returned). */
export type VerificationEvent = {
  id: string;
  action: "verified" | "revoked";
  country_code: string | null;
  legal_name: string | null;
  organization_type: string | null;
  registration_id: string | null;
  tax_id_type: string | null;
  tax_id: string | null;
  registered_address: string | null;
  payout_method: string | null;
  account_last4: string | null;
  bank_code: string | null;
  beneficiary_ref: string | null;
  reason: string | null;
  verified_by: string;
  verified_at: string;
};
export type Payouts = { available: boolean; reason: string; currencies: string[] };
export type VerificationRead = { verified: boolean; events: VerificationEvent[]; payouts: Payouts };
export type VerificationBody = {
  action: "verify" | "revoke";
  fields: Record<string, string>;
  evidence: Record<string, string>;
  reason: string | null;
};

export const transfers = {
  check: async (id: string) =>
    cast<ClearanceCheck>(
      await adminApi.get("/api/v1/admin/agency-invoices/{invoice_id}/clearance", {
        params: { invoice_id: id },
      }),
    ),
  clear: async (id: string, grant: string | null) =>
    cast<{ id: string; valid_until: string; bank_remark: string }>(
      await adminApi.post("/api/v1/admin/agency-invoices/{invoice_id}/clearance", undefined, {
        params: { invoice_id: id },
        init: grantHeaders(grant),
      }),
    ),
  report: async (id: string, body: ReportBody, grant: string | null) =>
    cast<{ id: string }>(
      await adminApi.post("/api/v1/admin/agency-invoices/{invoice_id}/transfer-report", body, {
        params: { invoice_id: id },
        init: grantHeaders(grant),
      }),
    ),
  exceptions: async () =>
    cast<{ exceptions: TransferException[]; more: boolean }>(
      await adminApi.get("/api/v1/admin/agency-transfer-exceptions"),
    ),
  resolve: async (
    id: string,
    body: { outcome: "confirmed" | "not_this_invoice"; reason: string; documents: Documents },
    grant: string | null,
  ) =>
    cast<{ id: string }>(
      await adminApi.post("/api/v1/admin/agency-transfer-exceptions/{exception_id}/resolution", body, {
        params: { exception_id: id },
        init: grantHeaders(grant),
      }),
    ),
};

export const invoices = {
  list: async (state: string, offset: number) =>
    cast<{ invoices: AgencyInvoice[]; total: number }>(
      await adminApi.get("/api/v1/admin/agency-invoices", page(offset, { state })),
    ),
  negative: async () =>
    cast<{
      agencies: {
        agency_id: string;
        currency: string;
        eligible_minor: number;
        reserved_minor: number;
        available_minor: number;
      }[];
    }>(await adminApi.get("/api/v1/admin/agency-invoices/negative-balances")),
  decide: async (id: string, body: { action: Decision; reason: string | null }, grant: string | null) =>
    cast<{ id: string; state: string }>(
      await adminApi.post("/api/v1/admin/agency-invoices/{invoice_id}/decision", body, {
        params: { invoice_id: id },
        init: grantHeaders(grant),
      }),
    ),
  /** 0106: record a payment made by hand (it moves no money): approved -> paid, the invoice's full amount. */
  pay: async (id: string, body: PaymentBody, grant: string | null) =>
    cast<{ id: string; state: string; payment_id: string }>(
      await adminApi.post("/api/v1/admin/agency-invoices/{invoice_id}/payment", body, {
        params: { invoice_id: id },
        init: grantHeaders(grant),
      }),
    ),
  /** 0106: after a void, the replacement record (same invoice): approved -> paid. */
  correctPayment: async (
    id: string,
    body: PaymentBody & { corrects_payment_id: string; correction_reason: string },
    grant: string | null,
  ) =>
    cast<{ id: string; state: string; payment_id: string }>(
      await adminApi.post("/api/v1/admin/agency-invoices/{invoice_id}/payment/correct", body, {
        params: { invoice_id: id },
        init: grantHeaders(grant),
      }),
    ),
  voidPayment: async (id: string, body: { reason: string }, grant: string | null) =>
    cast<{ id: string; state: string; payment_id: string }>(
      await adminApi.post("/api/v1/admin/agency-invoices/{invoice_id}/payment/void", body, {
        params: { invoice_id: id },
        init: grantHeaders(grant),
      }),
    ),
  /** A 60-second signed address of the PDF, served as an attachment (a download, never shown in the page). */
  document: async (id: string) =>
    cast<{ url: string; expires_in: number }>(
      await adminApi.get("/api/v1/admin/agency-invoices/{invoice_id}/document", {
        params: { invoice_id: id },
      }),
    ),
  balance: async (agencyId: string) =>
    cast<InvoiceBalance>(
      await adminApi.get("/api/v1/admin/agencies/{agency_id}/invoice-balance", agencyIdParams(agencyId)),
    ),
  setThreshold: async (
    agencyId: string,
    body: { currency: string; minimum_minor: number; reason: string },
    grant: string | null,
  ) =>
    cast<InvoiceBalance>(
      await adminApi.post("/api/v1/admin/agencies/{agency_id}/invoice-thresholds", body, {
        ...agencyIdParams(agencyId),
        init: grantHeaders(grant),
      }),
    ),
};
const agencyIdParams = (id: string) => ({ params: { agency_id: id } });

// ── The shadow ledger (0093): read only. Nothing here is paid; every answer says mode "shadow". ──
export type LedgerKind =
  | "gross_recognized"
  | "platform_allocation"
  | "creator_entitlement"
  | "tds_withheld"
  | "agency_commission_accrued"
  | "component_reversal"
  | "fx_settlement_adjustment"
  | "fx_final_share"
  | "fx_refund_difference"
  | "held_move";
export type LedgerTotal = {
  entry_kind: string;
  component: string;
  entries: number;
  amount_inr_paise: number;
};
/** A payout block in force for the creator (0084): its scope and reason, and how many; never a payment id. */
export type LedgerPayoutBlock = { scope: "creator" | "donation"; reason: string; count: number };
/** A provider's payout gate (0084): while no provider is ok, the batch close refuses the whole batch. */
export type LedgerPayoutGate = { provider: string; ok: boolean; reasons: string[] };
/** What the batch close would record instead of paying the creator; the first that applies, or null. */
export type LedgerExclusion =
  "account_missing" | "account_unverified" | "fx_unreconciled" | "payout_gate_closed" | "payout_block";
export type LedgerSummary = {
  mode: string;
  streamer_id: string;
  as_of: string;
  basis: string;
  payout_blocks: LedgerPayoutBlock[];
  payout_gate: LedgerPayoutGate[];
  excluded_reason: LedgerExclusion | null;
  eligible_net_inr_paise: number;
  reserved_inr_paise: number;
  adjustments_inr_paise: number;
  instructed_before_inr_paise: number;
  balance_inr_paise: number;
  retained_platform_inr_paise: number;
  waived_inr_paise: number;
  held_inr_paise: number;
  totals: LedgerTotal[];
  unsettled_fx: number;
};
export type LedgerEntry = {
  id: number;
  donation_id: string;
  streamer_id: string;
  entry_kind: string;
  component: string;
  currency: string;
  amount_minor: number;
  amount_inr_paise: number;
  provider: string;
  source_version: number;
  fee_bp: number | null;
  tds_bp: number | null;
  rate_bp: number | null;
  posted_at: string;
};
export type LedgerFxRecord = {
  donation_id: string;
  streamer_id: string;
  currency: string;
  amount_minor: number;
  amount_inr_paise: number;
  exchange_rate_inr: number;
  rate_date: string;
  rate_source: string;
  recorded_at: string;
  settled: boolean;
};
export type LedgerFx = {
  mode: string;
  limit: number;
  unsettled_count: number;
  unsettled_inr_paise: number;
  records: LedgerFxRecord[];
};

export const ledger = {
  summary: async (streamerId: string) =>
    cast<LedgerSummary>(
      await adminApi.get("/api/v1/admin/ledger/creators/{streamer_id}/summary", {
        params: { streamer_id: streamerId },
      }),
    ),
  entries: async (f: { streamer: string; kind: LedgerKind | ""; from: string; to: string }, offset: number) =>
    cast<{ mode: string; limit: number; offset: number; entries: LedgerEntry[] }>(
      await adminApi.get("/api/v1/admin/ledger/entries", {
        query: {
          limit: "50",
          offset: String(offset),
          ...(f.streamer ? { streamer_id: f.streamer } : {}),
          ...(f.kind ? { kind: f.kind } : {}),
          ...(f.from ? { date_from: `${f.from}T00:00:00Z` } : {}),
          ...(f.to ? { date_to: `${f.to}T23:59:59Z` } : {}),
        },
      }),
    ),
  fx: async (streamer: string) =>
    cast<LedgerFx>(
      await adminApi.get("/api/v1/admin/ledger/fx", {
        query: { limit: "50", ...(streamer ? { streamer_id: streamer } : {}) },
      }),
    ),
};

/** Integer minor units as a readable amount, with the currency's own number of decimals (INR 2, JPY 0). */
export function decimalsOf(currency: string) {
  try {
    return (
      new Intl.NumberFormat("en", { style: "currency", currency }).resolvedOptions().maximumFractionDigits ??
      2
    );
  } catch {
    return 2;
  }
}
export const major = (minor: number, currency: string) =>
  `${(minor / 10 ** decimalsOf(currency)).toFixed(decimalsOf(currency))} ${currency}`;
