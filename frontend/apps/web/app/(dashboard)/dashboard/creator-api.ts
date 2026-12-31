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

/** How the signed-in account may open this creator (backend/app/authz/access.py). */
export type AccessVia = "owner" | "linked" | "admin";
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
export type CreatorAgency = Schemas["CreatorAgency"];
/** 0120: the creator's own latest request to end its partnership; never the agency's, and never HyperChat's note. */
export type TerminationRequest = {
  id: string;
  state: string; // open, withdrawn, approved, refused, closed
  reason: string | null;
  created_at: string;
  closed_at: string | null;
};
export type SettingsPatch = Schemas["SettingsPatch"];
export type QueueItem = Schemas["QueueItem"];
export type QueueStatus = "pending" | "approved" | "rejected" | "all";
export type ModerationAction = Schemas["ModerationRequest"]["action"];
export type BannedDonor = Schemas["BannedDonor"];
export type Moderator = Schemas["Moderator"];
export type ModeratorPermissions = Schemas["ModeratorPermissionsPatch"];
export type Realtime = { key: string; cluster: string; auth_endpoint: string; channel: string };
export type ObsToken = {
  id: string;
  state: string;
  created_at: string | null;
  last_used_at: string | null;
  usage_count: number;
  expires_at: string | null;
  revoked_at: string | null;
  can_show: boolean; // this account may see the link again (Q-42); the server decides again when asked
};
/** The two links carry the token: answered once, by the create call only (backend/app/obs/tokens.py obs_urls). */
export type ObsLinks = {
  token: ObsToken;
  previous_tokens_revoking: number;
  player_url: string;
  media_source_url: string;
};
export type SoundboardTerms = Schemas["app__soundboard__models__TermsStatus"];
export type Board = Schemas["Board"];
export type Slot = Schemas["Slot"];
export type BoardChanges = Partial<Schemas["SoundboardChanges"]>; // each list defaults to [] on the server
export type SoundKind = "audio" | "image";
export type SoundFiles = { display_name: string; audio: File; image: File };
const UPLOAD_TIMEOUT_MS = 60_000; // up to 3 MB straight to storage: one attempt, never retried
const UPLOAD_FAILED: ApiResult<never> = {
  ok: false,
  error: { kind: "network", error: "The file did not reach storage. Please try again." },
};

/**
 * One file to the media bucket: the API answers a five-minute PUT URL for a key of its own making, the file goes
 * there with exactly the signed headers, and the key is then confirmed by the create, swap or replace call (which
 * checks the bytes). The PUT URL is a credential: it stays in this function and is never stored or logged.
 */
async function uploadSoundFile(streamer: string, kind: SoundKind, file: File): Promise<ApiResult<string>> {
  const ticket = await browserApi.post(
    "/api/v1/dashboard/streamers/{streamer}/soundboard/uploads",
    { kind, content_type: file.type, content_length: file.size },
    { params: { streamer } },
  );
  if (!ticket.ok) return ticket;
  try {
    const put = await fetch(ticket.data.upload_url, {
      method: "PUT",
      headers: ticket.data.required_headers,
      body: file,
      credentials: "omit",
      signal: AbortSignal.timeout(UPLOAD_TIMEOUT_MS),
    });
    if (!put.ok) return UPLOAD_FAILED;
  } catch {
    return UPLOAD_FAILED;
  }
  return { ok: true, status: 200, data: ticket.data.key };
}

async function uploadPair(streamer: string, sound: SoundFiles) {
  const audio = await uploadSoundFile(streamer, "audio", sound.audio);
  if (!audio.ok) return audio;
  const image = await uploadSoundFile(streamer, "image", sound.image);
  if (!image.ok) return image;
  return {
    ok: true as const,
    status: 200,
    data: { display_name: sound.display_name, audio_key: audio.data, image_key: image.data },
  };
}
export type Transcription = { status: string; transcript: string | null };
export type ImageKind = "profile" | "background";
export type CurrentImage = {
  url: string | null;
  validated: boolean;
  quality_warning: boolean | null;
  uploaded_at: string | null;
};
const IMAGE_TIMEOUT_MS = 60_000; // up to 10 MB, decoded and resized by the API: one attempt, never retried

/**
 * The legal gate (migration 0091, docs/legal-acceptance.md): every creator route answers 403
 * legal_acceptance_required, or 503 legal_registry_unavailable, until the account has recorded the current documents.
 * Every creator call below goes through `watched`, so one place tells the dashboard to show the legal screen again.
 */
const LEGAL_CODES = new Set(["legal_acceptance_required", "legal_registry_unavailable"]);
const legalListeners = new Set<() => void>();
export function onLegalBlock(listener: () => void) {
  legalListeners.add(listener);
  return () => void legalListeners.delete(listener);
}
function notice(code: unknown) {
  if (typeof code === "string" && LEGAL_CODES.has(code)) for (const listener of legalListeners) listener();
}
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- any call's arguments pass through unchanged
function watched<T extends Record<string, (...args: any[]) => Promise<unknown>>>(api: T): T {
  const out: Record<string, unknown> = {};
  for (const [name, call] of Object.entries(api)) {
    out[name] = async (...args: unknown[]) => {
      const r = (await call(...args)) as { ok?: boolean; error?: { code?: unknown } };
      if (r && r.ok === false) notice(r.error?.code);
      return r;
    };
  }
  return out as T;
}

export type LegalStatus = Schemas["app__dashboard__models__TermsStatus"];
export type LegalDocument = Schemas["LegalDocument"];

/** The account's own legal records: open without acceptance, so never watched (a refusal here is shown here). */
export const legalApi = {
  status: () => browserApi.get("/api/v1/me/terms"),
  /** Exactly the version and hash that were shown: terms are accepted, notices acknowledged. */
  record: (doc: LegalDocument & { version: string; sha256: string }) =>
    browserApi.post(doc.action === "accepted" ? "/api/v1/me/terms/accept" : "/api/v1/me/terms/acknowledge", {
      document_key: doc.document_key,
      version: doc.version,
      sha256: doc.sha256,
    }),
};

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
    if (typeof body === "object" && body && "code" in body) notice(body.code);
    return { ok: false, error };
  } catch {
    return { ok: false, error: "The export could not be downloaded. Please try again." };
  }
}

export const creatorApi = watched({
  creators: async () => cast<MyCreators>(await browserApi.get("/api/v1/me/streamers")),
  onboarding: async () => cast<{ creators: Checklist[] }>(await browserApi.get("/api/v1/me/onboarding")),
  kyc: async () => cast<KycStatus>(await browserApi.get("/api/v1/me/kyc")),
  acknowledgePan: () => browserApi.post("/api/v1/me/kyc/pan-acknowledgement"),
  interactions: (streamer: string, cursor: string | null) =>
    browserApi.get("/api/v1/dashboard/streamers/{streamer}/donations", {
      params: { streamer },
      query: cursor ? { limit: "20", cursor } : { limit: "20" },
    }),
  /** The creator's own agency partnership: its name, status and dates; the API gives no commission or reason. */
  agency: (streamer: string) =>
    browserApi.get("/api/v1/dashboard/streamers/{streamer}/agency", { params: { streamer } }),
  /** The creator's owner only: a linked account gets 403 owner_only. */
  termination: async (streamer: string) =>
    cast<{ request: TerminationRequest | null }>(
      await browserApi.get("/api/v1/dashboard/streamers/{streamer}/agency/termination-request", {
        params: { streamer },
      }),
    ),
  requestTermination: (streamer: string, reason: string | null) =>
    browserApi.post(
      "/api/v1/dashboard/streamers/{streamer}/agency/termination-request",
      { reason },
      { params: { streamer } },
    ),
  withdrawTermination: (streamer: string) =>
    browserApi.post("/api/v1/dashboard/streamers/{streamer}/agency/termination-request/withdraw", undefined, {
      params: { streamer },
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
  queue: (streamer: string, status: QueueStatus, cursor: string | null) =>
    browserApi.get("/api/v1/dashboard/streamers/{streamer}/moderation/queue", {
      params: { streamer },
      query: cursor ? { status, limit: "50", cursor } : { status, limit: "50" },
    }),
  moderate: (streamer: string, donationId: string, action: ModerationAction, reason?: string) =>
    browserApi.post(
      "/api/v1/dashboard/streamers/{streamer}/donations/{donation_id}/moderation",
      reason === undefined ? { action } : { action, reason },
      { params: { streamer, donation_id: donationId } },
    ),
  /** Short-lived signed URLs for one interaction's own media (asked on the creator's click only; never stored). */
  donationMedia: (streamer: string, donationId: string) =>
    browserApi.post("/api/v1/dashboard/streamers/{streamer}/donations/{donation_id}/media", undefined, {
      params: { streamer, donation_id: donationId },
    }),
  obsTokens: async (streamer: string) =>
    cast<{ tokens: ObsToken[] }>(
      await browserApi.get("/api/v1/dashboard/streamers/{streamer}/obs-tokens", { params: { streamer } }),
    ),
  createObsToken: async (streamer: string) =>
    cast<ObsLinks>(
      await browserApi.post("/api/v1/dashboard/streamers/{streamer}/obs-tokens", undefined, {
        params: { streamer },
      }),
    ),
  revealObsLink: async (streamer: string, tokenId: string) =>
    cast<Pick<ObsLinks, "player_url" | "media_source_url">>(
      await browserApi.post(
        "/api/v1/dashboard/streamers/{streamer}/obs-tokens/{token_id}/reveal",
        undefined,
        { params: { streamer, token_id: tokenId } },
      ),
    ),
  revokeObsToken: async (streamer: string, tokenId: string) =>
    cast<{ token: ObsToken }>(
      await browserApi.delete("/api/v1/dashboard/streamers/{streamer}/obs-tokens/{token_id}", {
        params: { streamer, token_id: tokenId },
      }),
    ),
  replay: async (streamer: string, donationId: string) =>
    cast<{ result: string; donation_id: string }>(
      await browserApi.post(
        "/api/v1/dashboard/streamers/{streamer}/donations/{donation_id}/replay",
        undefined,
        {
          params: { streamer, donation_id: donationId },
        },
      ),
    ),
  transcription: async (streamer: string, donationId: string) =>
    cast<Transcription>(
      await browserApi.get("/api/v1/dashboard/streamers/{streamer}/donations/{donation_id}/transcription", {
        params: { streamer, donation_id: donationId },
      }),
    ),
  requestTranscription: async (streamer: string, donationId: string) =>
    cast<Transcription>(
      await browserApi.post(
        "/api/v1/dashboard/streamers/{streamer}/donations/{donation_id}/transcription",
        undefined,
        {
          params: { streamer, donation_id: donationId },
        },
      ),
    ),
  /** Read only: the Custom Soundboard terms are accepted elsewhere (owner decision), so no accept call exists here. */
  soundboardTerms: (streamer: string) =>
    browserApi.get("/api/v1/dashboard/streamers/{streamer}/soundboard/terms", { params: { streamer } }),
  board: (streamer: string) =>
    browserApi.get("/api/v1/dashboard/streamers/{streamer}/soundboard", { params: { streamer } }),
  changeBoard: (streamer: string, changes: BoardChanges) =>
    browserApi.patch(
      "/api/v1/dashboard/streamers/{streamer}/soundboard",
      { hide: [], update: [], reorder: [], unhide: [], ...changes },
      { params: { streamer } },
    ),
  restoreBoard: (streamer: string) =>
    browserApi.post("/api/v1/dashboard/streamers/{streamer}/soundboard/restore-defaults", undefined, {
      params: { streamer },
    }),
  /** A new sound of the creator's own (both files uploaded first). */
  addSound: async (streamer: string, sound: SoundFiles) => {
    const body = await uploadPair(streamer, sound);
    if (!body.ok) return body;
    return browserApi.post("/api/v1/dashboard/streamers/{streamer}/soundboard/slots", body.data, {
      params: { streamer },
    });
  },
  /** A new sound in a swappable place: spends one swap of the API's budget and starts that place's cooldown. */
  swapSound: async (streamer: string, index: number, sound: SoundFiles) => {
    const body = await uploadPair(streamer, sound);
    if (!body.ok) return body;
    return browserApi.put("/api/v1/dashboard/streamers/{streamer}/soundboard/swappable/{index}", body.data, {
      params: { streamer, index: String(index) },
    });
  },
  replaceSoundFile: async (streamer: string, slotId: string, kind: SoundKind, file: File) => {
    const key = await uploadSoundFile(streamer, kind, file);
    if (!key.ok) return key;
    return kind === "audio"
      ? browserApi.patch(
          "/api/v1/dashboard/streamers/{streamer}/soundboard/slots/{slot_id}/audio",
          { audio_key: key.data },
          { params: { streamer, slot_id: slotId } },
        )
      : browserApi.patch(
          "/api/v1/dashboard/streamers/{streamer}/soundboard/slots/{slot_id}/image",
          { image_key: key.data },
          { params: { streamer, slot_id: slotId } },
        );
  },
  deleteSound: (streamer: string, slotId: string) =>
    browserApi.delete("/api/v1/dashboard/streamers/{streamer}/soundboard/slots/{slot_id}", {
      params: { streamer, slot_id: slotId },
    }),
  /** A two-minute signed URL for one of the board's own sounds: asked on each click, never stored. */
  playSound: (streamer: string, slotId: string) =>
    browserApi.post(
      "/api/v1/dashboard/streamers/{streamer}/soundboard/play",
      { slot_id: slotId },
      { params: { streamer } },
    ),
  bans: (streamer: string) =>
    browserApi.get("/api/v1/dashboard/streamers/{streamer}/moderation/banned-donors", {
      params: { streamer },
    }),
  unban: (streamer: string, banId: string) =>
    browserApi.post(
      "/api/v1/dashboard/streamers/{streamer}/moderation/banned-donors/{ban_id}/unban",
      undefined,
      {
        params: { streamer, ban_id: banId },
      },
    ),
  moderators: (streamer: string) =>
    browserApi.get("/api/v1/dashboard/streamers/{streamer}/moderators", { params: { streamer } }),
  addModerator: (streamer: string, body: Schemas["ModeratorCreate"]) =>
    browserApi.post("/api/v1/dashboard/streamers/{streamer}/moderators", body, { params: { streamer } }),
  updateModerator: (streamer: string, moderatorId: string, body: ModeratorPermissions) =>
    browserApi.patch("/api/v1/dashboard/streamers/{streamer}/moderators/{moderator_id}", body, {
      params: { streamer, moderator_id: moderatorId },
    }),
  removeModerator: (streamer: string, moderatorId: string) =>
    browserApi.delete("/api/v1/dashboard/streamers/{streamer}/moderators/{moderator_id}", {
      params: { streamer, moderator_id: moderatorId },
    }),
  /** This session's own dashboard channel and the Pusher key; 503 when realtime is not configured. */
  realtime: async (streamer: string) =>
    cast<Realtime>(
      await browserApi.get("/api/v1/dashboard/streamers/{streamer}/realtime", { params: { streamer } }),
    ),
  /** Authorizes one private channel for one socket (session cookie + CSRF, as every dashboard write). */
  pusherAuth: async (socketId: string, channel: string) =>
    cast<{ auth: string }>(
      await browserApi.post("/api/v1/realtime/pusher/auth", {
        socket_id: socketId,
        channel_name: channel,
      } as never),
    ),
  access: async (streamer: string) =>
    cast<{ access: AccessVia }>(
      await browserApi.get("/api/v1/streamers/{streamer}/access", { params: { streamer } }),
    ),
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
});
