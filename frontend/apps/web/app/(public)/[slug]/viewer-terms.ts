"use client";

import type { ApiResult, Schemas } from "@hyperchat/api-client";
import { useCallback, useEffect, useState } from "react";
import { donorApi } from "./donor-api";

// Viewer Interaction Terms at checkout (L-C, docs/legal-acceptance.md): the logic only; the box is viewer-terms-box.tsx.

export type ViewerTermsStatus = Schemas["ViewerTermsStatus"];
export type ViewerTermsDocument = Schemas["ViewerTermsDocument"];
export type ViewerTermsConfirmation = Schemas["ViewerTermsConfirmation"];

/**
 * The document the donor must confirm: only while the API requires it (the operator's switch) and one is in effect.
 * With the switch off nothing is shown or sent, so the page never refuses a donation the API would take.
 */
export function termsToConfirm(status: ViewerTermsStatus | null): ViewerTermsDocument | null {
  return status?.required && status.viewer_terms ? status.viewer_terms : null;
}

/** A checkout refused for the terms: the switch went on, or the version in effect changed. */
export function isTermsRefusal(result: ApiResult<unknown>): boolean {
  return (
    !result.ok &&
    result.error.kind === "http" &&
    result.error.status === 409 &&
    (result.error.code === "viewer_terms_required" || result.error.code === "viewer_terms_version_mismatch")
  );
}

/**
 * A page path of the website (forwarded on this host), exactly the shape migration 0091 allows for a registered page
 * (`legal_documents.public_path`), so the link opens the page whose hash the donor confirms; anything else falls
 * back to the known page.
 */
export const termsHref = (doc: ViewerTermsDocument) =>
  /^\/[a-z0-9][a-z0-9/-]{0,119}$/.test(doc.public_path) ? doc.public_path : "/viewer-terms";

/**
 * The terms state of one donation form. The tick is kept as the hash it was given for, so a new version is never
 * ticked: `confirmation` is exactly the version and hash on screen when the donor ticked. A failed read (or an API
 * without L-C) means nothing to confirm; the checkout's 409 then brings the terms back through `reload`.
 */
export function useViewerTerms() {
  const [status, setStatus] = useState<ViewerTermsStatus | null>(null);
  const [tickedHash, setTickedHash] = useState<string | null>(null);

  const load = useCallback(async (fresh: boolean) => {
    const result = await donorApi.viewerTerms(fresh);
    setStatus(result.ok ? result.data : null);
    setTickedHash(null);
    return result.ok ? result.data : null;
  }, []);

  useEffect(() => {
    let live = true;
    void donorApi.viewerTerms().then((result) => live && setStatus(result.ok ? result.data : null));
    return () => {
      live = false;
    };
  }, []);

  const doc = termsToConfirm(status);
  const ticked = !!doc && tickedHash === doc.sha256;
  return {
    doc,
    ticked,
    setTicked: (on: boolean) => setTickedHash(on && doc ? doc.sha256 : null),
    confirmation: ticked && doc ? { version: doc.version, sha256: doc.sha256 } : null,
    /** After a 409: read again past every cache, untick, and say what the donor has to do now. */
    reload: async (): Promise<string> => {
      const read = status !== null; // the terms were read before: otherwise nothing was ever shown to be "updated"
      const next = termsToConfirm(await load(true));
      if (next && !read) return "Please read the Viewer Interaction Terms and confirm them before you send.";
      if (next) return "The Viewer Interaction Terms have been updated. Please read them and confirm again.";
      return "Your message could not be sent right now. Please try again in a moment.";
    },
  };
}
