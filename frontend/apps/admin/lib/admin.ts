"use client";

import type { ApiResult } from "@hyperchat/api-client";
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
        },
      ),
    ),
  reject: async (signupId: string, reason: string) =>
    cast<ApplicationDetail>(
      await adminApi.post("/api/v1/admin/applications/{signup_id}/reject", { reason }, id(signupId)),
    ),
  reopen: async (signupId: string, note: string | null, grant: string | null) =>
    cast<ApplicationDetail>(
      await adminApi.post(
        "/api/v1/admin/applications/{signup_id}/reopen",
        { note },
        {
          ...id(signupId),
          init: grantHeaders(grant),
        },
      ),
    ),
  note: async (signupId: string, note: string) =>
    cast<ApplicationDetail>(
      await adminApi.post("/api/v1/admin/applications/{signup_id}/notes", { note }, id(signupId)),
    ),
  invite: async (signupId: string, grant: string | null) =>
    cast<Issued & { replaced_invites: number }>(
      await adminApi.post("/api/v1/admin/applications/{signup_id}/invite", undefined, {
        ...id(signupId),
        init: grantHeaders(grant),
      }),
    ),
  invites: async (status: "pending" | "all") =>
    cast<{ invites: Invite[] }>(
      await adminApi.get("/api/v1/admin/invites", { query: { status, limit: "200" } }),
    ),
  revokeInvite: async (inviteId: string) =>
    cast<{ success: boolean }>(
      await adminApi.post("/api/v1/admin/invites/{invite_id}/revoke", undefined, {
        params: { invite_id: inviteId },
      }),
    ),
  createInvite: async (
    body: { email: string; role: string; streamer_id: string | null },
    grant: string | null,
  ) => cast<Issued>(await adminApi.post("/api/v1/auth/invites", body, { init: grantHeaders(grant) })),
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

export function outcomeOf(r: ApiResult<unknown>): Outcome {
  if (r.ok) return { kind: "done" };
  const e = r.error;
  if (e.kind === "unauthorized") return { kind: "signedOut" };
  if (e.kind === "http" && e.reason === "mfa_required") return { kind: "passkey" };
  if (e.kind === "http" && e.status < 500) return { kind: "refused", text: e.error };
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

export const creators = {
  list: async (q: string, status: string, offset: number) =>
    cast<{ total: number; creators: Creator[] }>(
      await adminApi.get(
        "/api/v1/admin/creators",
        page(offset, { ...(q ? { q } : {}), ...(status ? { status } : {}) }),
      ),
    ),
  create: async (body: NewCreator, grant: string | null) =>
    cast<{ creator: Creator }>(
      await adminApi.post(
        "/api/v1/admin/creators",
        { razorpay_account: "primary", ...body },
        {
          init: grantHeaders(grant),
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
        },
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
  change: async (id: string, patch: UserPatch, grant: string | null) =>
    cast<{ user: AdminUser; changed: string[]; sessions_revoked: number }>(
      await adminApi.patch("/api/v1/admin/users/{user_id}", patch, {
        ...user(id),
        init: grantHeaders(grant),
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
        { ...user(id), init: grantHeaders(grant) },
      ),
    ),
  revokeSessions: async (id: string) =>
    cast<{ sessions_revoked: number }>(
      await adminApi.post("/api/v1/admin/users/{user_id}/sessions/revoke", undefined, user(id)),
    ),
};
