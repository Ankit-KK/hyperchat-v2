import { describe, expect, it } from "vitest";
import { isRestrictedRefusal, portalView, RESTRICTED_NOTICE, SUSPENDED_NOTICE } from "./access";

describe("portalView (0080)", () => {
  it("an active agency with full access: every section, invitations and invoices, no notice", () => {
    expect(portalView({ status: "active", portal_access: "full" })).toEqual({
      sections: ["overview", "creators", "agreements", "invitations", "invoices", "profile"],
      canInvite: true,
      canSubmit: true,
      notice: null,
    });
  });

  it("an API before 0080 (no portal_access) is full access", () => {
    expect(portalView({ status: "active" }).sections).toHaveLength(6);
  });

  it("suspended: every section to read, no invitation, no invoice upload or submission, a neutral notice", () => {
    expect(portalView({ status: "suspended", portal_access: "full" })).toEqual({
      sections: ["overview", "creators", "agreements", "invitations", "invoices", "profile"],
      canInvite: false,
      canSubmit: false,
      notice: SUSPENDED_NOTICE,
    });
  });

  it("closed with restricted access: the invoices only, and it may still submit (OD-P5)", () => {
    expect(portalView({ status: "closed", portal_access: "restricted" })).toEqual({
      sections: ["invoices"],
      canInvite: false,
      canSubmit: true,
      notice: RESTRICTED_NOTICE,
    });
  });

  it("an unknown access value gets the restricted allow-list, as the API does", () => {
    expect(portalView({ status: "active", portal_access: "something-new" }).sections).toEqual(["invoices"]);
  });

  it("the notices name no cause, hold, verdict or identity check", () => {
    for (const notice of [SUSPENDED_NOTICE, RESTRICTED_NOTICE])
      expect(notice).not.toMatch(/cause|hold|fraud|breach|PAN|verdict|match|identity|withheld/i);
  });
});

describe("isRestrictedRefusal", () => {
  const refusal = (status: number, code: string | null) => ({
    ok: false as const,
    error: { kind: "http" as const, status, error: "x", code },
  });
  it("is only a 403 agency_restricted", () => {
    expect(isRestrictedRefusal(refusal(403, "agency_restricted"))).toBe(true);
    expect(isRestrictedRefusal(refusal(403, "bad_csrf"))).toBe(false);
    expect(isRestrictedRefusal(refusal(409, "agency_restricted"))).toBe(false);
    expect(isRestrictedRefusal({ ok: true, status: 200, data: {} })).toBe(false);
  });
});
