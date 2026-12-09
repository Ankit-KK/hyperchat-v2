"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { agreementText } from "./agency-agreements";
import { browserApi } from "./browser-api";

/**
 * The agency link to the creator application: https://<public host>/apply?agency_invite=<token> (migration 0078,
 * backend/app/routers/signups.py). The token is a secret for one address. It is taken out of the address before
 * anything else happens, kept in this hook's memory only (never storage, never logged), and sent only to
 * POST /signups/agency-invitation and POST /signups, without credentials.
 */
export const INVITE_PARAM = "agency_invite";
const TOKEN = /^[0-9a-f]{64}$/; // the backend's INVITE pattern
const HASH = /^[0-9a-f]{64}$/;

export type Invite =
  | { kind: "checking" }
  /** Malformed, unknown, used, revoked or expired, or the agency is not active (404 invalid_invitation). */
  | { kind: "invalid" }
  /** 503, or no agreement text here whose hash is the configured one: nothing to accept. */
  | { kind: "unavailable" }
  /** Any other refusal (origin, rate limit) or no answer: the API's own sentence. */
  | { kind: "refused"; message: string }
  | { kind: "ready"; agency: string; version: string; sha256: string; text: string };

/** The token, or null without one. The parameter leaves the address (history.replaceState) even when malformed. */
export function takeInviteFromAddress(): string | null {
  const url = new URL(window.location.href);
  if (!url.searchParams.has(INVITE_PARAM)) return null;
  const token = url.searchParams.get(INVITE_PARAM) ?? "";
  url.searchParams.delete(INVITE_PARAM);
  window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
  return token;
}

const UNREACHABLE = "The service could not be reached. Please try again.";

export async function lookUpInvite(token: string, texts?: Readonly<Record<string, string>>): Promise<Invite> {
  if (!TOKEN.test(token)) return { kind: "invalid" }; // never sent: it cannot be a link HyperChat issued
  const result = await browserApi.post(
    "/api/v1/public/signups/agency-invitation",
    { agency_invite: token },
    { credentials: "omit" },
  );
  if (!result.ok) {
    const { error } = result;
    if (error.kind === "http" && error.status === 404) return { kind: "invalid" };
    if (error.kind === "http" && error.status === 503) return { kind: "unavailable" };
    return { kind: "refused", message: error.kind === "http" ? error.error : UNREACHABLE };
  }
  const data = (result.data ?? {}) as Record<string, unknown>;
  const { agency_name: agency, agreement_version: version, agreement_sha256: sha256 } = data;
  if (typeof agency !== "string" || !agency || typeof version !== "string" || typeof sha256 !== "string")
    return { kind: "unavailable" };
  const text = HASH.test(sha256) ? await agreementText(version, sha256, texts) : null;
  return text === null ? { kind: "unavailable" } : { kind: "ready", agency, version, sha256, text };
}

export type AgencyFields = {
  agency_invite: string;
  agreement_version: string;
  agreement_sha256: string;
  accept_agreement: true;
};

/**
 * The /apply page's agency link. `invite` is null without one, or after the applicant chose to apply without it
 * (`applyWithout`): the invitation is never dropped otherwise.
 */
export function useAgencyInvite(texts?: Readonly<Record<string, string>>) {
  const token = useRef<string | null>(null);
  const taken = useRef(false);
  const [invite, setInvite] = useState<Invite | null>(null);
  /** Bumped with every answer applied: the acceptance box is a new one (unticked) for each agreement shown. */
  const [round, setRound] = useState(0);
  /** A lookup is running: nothing may be accepted or sent until its answer is shown. */
  const [rechecking, setRechecking] = useState(false);

  const check = useCallback(async () => {
    const current = token.current;
    if (current === null) return;
    setRechecking(true);
    setInvite((shown) => (shown?.kind === "ready" ? shown : { kind: "checking" })); // a shown form keeps its answers
    const next = await lookUpInvite(current, texts);
    if (token.current === current) {
      setRound((n) => n + 1);
      setInvite(next);
    }
    setRechecking(false);
  }, [texts]);

  useEffect(() => {
    if (taken.current) return; // Strict Mode runs this twice on one instance; the address is read once
    taken.current = true;
    token.current = takeInviteFromAddress();
    void check();
  }, [check]);

  return {
    invite,
    round,
    rechecking,
    check,
    /** The applicant's explicit choice: the token is forgotten and the form sends a plain application. */
    applyWithout: useCallback(() => {
      token.current = null;
      setInvite(null);
    }, []),
    /** POST /signups answered 503 for the agency fields: the invitation stays, the state says so. */
    unavailable: useCallback(() => setInvite({ kind: "unavailable" }), []),
    /** The four fields POST /signups takes together, once the applicant accepted the shown agreement. */
    fields: (accepted: boolean): AgencyFields | null =>
      accepted && !rechecking && invite?.kind === "ready" && token.current
        ? {
            agency_invite: token.current,
            agreement_version: invite.version,
            agreement_sha256: invite.sha256,
            accept_agreement: true,
          }
        : null,
  };
}
