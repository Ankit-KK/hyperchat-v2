import type { ApiResult } from "@hyperchat/api-client";

/**
 * What the portal offers an agency (migration 0080, docs/agency-program.md "Access"). The API decides: the session
 * carries the agency's status and `portal_access`, and every route checks again. This only keeps the screens from
 * offering what the API would refuse. It never shows why: the session carries no cause, hold or identity check, and
 * nothing here may add one.
 */
export type AgencyState = { status: string; portal_access?: string };
export type Section = "overview" | "creators" | "agreements" | "invitations" | "invoices" | "profile";

export type PortalView = {
  sections: Section[];
  /** POST /invitations: only an active agency (a suspended one is refused). */
  canInvite: boolean;
  /** Invoice upload and submission: an active agency, or a closed one with restricted access (OD-P5). */
  canSubmit: boolean;
  notice: string | null;
};

export const SUSPENDED_NOTICE =
  "Your agency is suspended. Until HyperChat reinstates it, you cannot invite creators or upload or submit " +
  "invoices. Your balance and invoices stay visible here. For details, contact HyperChat support.";
export const RESTRICTED_NOTICE =
  "Your agency is closed. You can still see your balance and submit invoices for what it earned before it closed. " +
  "For details, contact HyperChat support.";

export function portalView(agency: AgencyState): PortalView {
  // A session whose access is anything but "full" gets the restricted allow-list: the API's own default.
  const restricted = agency.portal_access !== undefined && agency.portal_access !== "full";
  const active = agency.status === "active";
  return {
    sections: restricted
      ? ["invoices"]
      : ["overview", "creators", "agreements", "invitations", "invoices", "profile"],
    canInvite: active && !restricted,
    canSubmit: active || restricted,
    notice: restricted ? RESTRICTED_NOTICE : agency.status === "suspended" ? SUSPENDED_NOTICE : null,
  };
}

/** 403 agency_restricted: the agency's access changed while the page was open; the session must be read again. */
export function isRestrictedRefusal(result: ApiResult<unknown>): boolean {
  return (
    !result.ok &&
    result.error.kind === "http" &&
    result.error.status === 403 &&
    result.error.code === "agency_restricted"
  );
}
