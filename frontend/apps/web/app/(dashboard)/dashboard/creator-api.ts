"use client";

import type { ApiResult, Schemas } from "@hyperchat/api-client";
import { API_BASE_URL } from "../../../lib/api";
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

export type Interaction = Schemas["DonationItem"];
export type InteractionStats = Schemas["DonationStats"];
export type Settings = Schemas["DashboardSettings"];
export type SettingsPatch = Schemas["SettingsPatch"];
export type ImageKind = "profile" | "background";
export type CurrentImage = {
  url: string | null;
  validated: boolean;
  quality_warning: boolean | null;
  uploaded_at: string | null;
};
const IMAGE_TIMEOUT_MS = 60_000; // up to 10 MB, decoded and resized by the API: one attempt, never retried

/** The CSV is not JSON, so it is fetched here; a refusal's body is the API's usual { error }. */
async function exportCsv(
  streamer: string,
  from: string,
  to: string,
): Promise<{ ok: true; blob: Blob } | { ok: false; error: string }> {
  const url = `${API_BASE_URL}/api/v1/dashboard/streamers/${encodeURIComponent(streamer)}/donations/export.csv?${new URLSearchParams({ from, to })}`;
  try {
    const res = await fetch(url, { credentials: "include", signal: AbortSignal.timeout(60_000) });
    if (res.ok) return { ok: true, blob: await res.blob() };
    const body: unknown = await res.json().catch(() => null);
    const error =
      typeof body === "object" && body && "error" in body && typeof body.error === "string"
        ? body.error
        : `Export failed (HTTP ${res.status})`;
    return { ok: false, error };
  } catch {
    return { ok: false, error: "The export could not be downloaded. Please try again." };
  }
}

export const creatorApi = {
  creators: async () => cast<MyCreators>(await browserApi.get("/api/v1/me/streamers")),
  onboarding: async () => cast<{ creators: Checklist[] }>(await browserApi.get("/api/v1/me/onboarding")),
  kyc: async () => cast<KycStatus>(await browserApi.get("/api/v1/me/kyc")),
  acknowledgePan: () => browserApi.post("/api/v1/me/kyc/pan-acknowledgement"),
  interactions: (streamer: string, cursor: string | null) =>
    browserApi.get("/api/v1/dashboard/streamers/{streamer}/donations", {
      params: { streamer },
      query: cursor ? { limit: "20", cursor } : { limit: "20" },
    }),
  stats: (streamer: string) =>
    browserApi.get("/api/v1/dashboard/streamers/{streamer}/donations/stats", { params: { streamer } }),
  exportCsv,
  settings: (streamer: string) =>
    browserApi.get("/api/v1/dashboard/streamers/{streamer}/settings", { params: { streamer } }),
  /** Only the changed fields: an absent field is left as it is (and an old value is never re-checked). */
  saveSettings: (streamer: string, changes: SettingsPatch) =>
    browserApi.patch("/api/v1/dashboard/streamers/{streamer}/settings", changes, { params: { streamer } }),
  rename: (streamer: string, name: string) =>
    browserApi.put("/api/v1/dashboard/streamers/{streamer}/name", { name }, { params: { streamer } }),
  images: async (streamer: string) =>
    cast<Record<ImageKind, CurrentImage>>(
      await browserApi.get("/api/v1/streamers/{streamer}/images", { params: { streamer } }),
    ),
  /** The picture as the raw body with its own type; the API validates, crops and resizes it. */
  uploadImage: (streamer: string, kind: ImageKind, file: File) =>
    browserApi.put(
      kind === "profile"
        ? "/api/v1/streamers/{streamer}/images/profile"
        : "/api/v1/streamers/{streamer}/images/background",
      undefined,
      { params: { streamer }, raw: { body: file, type: file.type }, timeoutMs: IMAGE_TIMEOUT_MS },
    ),
  /** Starts (or resumes) the owner's Didit session; the answer's url is the provider's page. */
  startKyc: async () =>
    cast<{ session_id: string; status: string; url: string }>(
      await browserApi.post("/api/v1/me/kyc/session"),
    ),
};
