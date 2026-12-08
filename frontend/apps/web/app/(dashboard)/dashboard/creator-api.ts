"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { browserApi } from "../../../lib/browser-api";

/**
 * The signed-in creator's own reads and the two onboarding writes. The session cookie goes with every call and the
 * CSRF token (from GET /auth/session) with every write. These answers are untyped in the OpenAPI document (dict
 * routes), so they are typed here, at this one boundary, from backend/app/routers/{streamers,dashboard,kyc}.py.
 */
export type CreatorRef = { id: string; slug: string; name: string };
export type MyCreators = { is_admin: boolean; streamers: CreatorRef[] };

export type ChecklistRow = { condition: string; state: string; detail: string | null; blocking: boolean };
export type Checklist = {
  streamer_id: string;
  slug: string;
  status: string;
  track: string | null;
  qualifies_for_auto_activation: boolean;
  ready_for_activation: boolean;
  conditions: ChecklistRow[];
};

export type KycStatus = {
  approved: boolean;
  state: string;
  owns_creator: boolean;
  available: boolean;
  can_start: boolean;
  pan_status: string;
  payout_hold: { held: boolean; reason: string | null; since: string | null };
  pan_acknowledgement: { text: string; text_version: string; current: boolean };
};

const cast = <T>(result: ApiResult<unknown>) => result as ApiResult<T>;

export const creatorApi = {
  creators: async () => cast<MyCreators>(await browserApi.get("/api/v1/me/streamers")),
  onboarding: async () => cast<{ creators: Checklist[] }>(await browserApi.get("/api/v1/me/onboarding")),
  terms: () => browserApi.get("/api/v1/me/terms"),
  /** The version must be the one GET /me/terms named: the API refuses any other (409), never picks one itself. */
  acceptTerms: (version: string) => browserApi.post("/api/v1/me/terms/accept", { version }),
  kyc: async () => cast<KycStatus>(await browserApi.get("/api/v1/me/kyc")),
  acknowledgePan: () => browserApi.post("/api/v1/me/kyc/pan-acknowledgement"),
  /** Starts (or resumes) the owner's Didit session; the answer's url is the provider's page. */
  startKyc: async () =>
    cast<{ session_id: string; status: string; url: string }>(
      await browserApi.post("/api/v1/me/kyc/session"),
    ),
};
