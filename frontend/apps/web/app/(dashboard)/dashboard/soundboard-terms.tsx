"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useId, useRef, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { creatorApi, type CreatorRef, type SoundboardTerms } from "./creator-api";

/**
 * The Custom Soundboard terms and the owner's acceptance. The API gives only the current version's id, so the text is
 * held here, per version, and Accept is offered only for a version whose full text is on screen. The text of
 * soundboard-2026-12-20 is the owner-approved r3 text (2026-12-20), word for word.
 */
export const TERMS_TEXT: Record<string, [title: string, body: string][]> = {
  "soundboard-2026-12-20": [
    [
      "Invitation-Only Access",
      "The Custom Soundboard is an exclusive, invitation-only premium feature. Access to the feature is not included in any subscription plan and cannot be purchased separately by creators. Eligible creators may offer their approved custom sounds for paid playback by viewers through HyperChat, subject to the applicable platform rules. Access requires acceptance of these Terms and Conditions.",
    ],
    [
      "Monthly Content Requirement",
      "The creator must publish at least one reel per calendar month featuring HyperChat.",
    ],
    [
      "Tag Requirement",
      "Every qualifying reel must tag HyperChat's official Instagram account: @hype.rchat.",
    ],
    [
      "Content Authenticity",
      "The reel must genuinely showcase or promote HyperChat. Low-effort, misleading, spam, AI-generated spam, or unrelated content does not count.",
    ],
    [
      "Content Rights",
      "The creator confirms that they own or have obtained the necessary permissions and licences for all audio, video, images, music and other content used in promotional reels or uploaded to the Custom Soundboard, including its commercial use and paid playback where applicable.",
    ],
    [
      "Compliance",
      "The creator must comply with HyperChat's Terms of Service, Community Guidelines, and applicable platform policies.",
    ],
    [
      "Revocation",
      "HyperChat may revoke access if the creator fails the monthly requirement, removes the required tag, violates the terms, or misuses the feature.",
    ],
    [
      "No Guaranteed Availability",
      "HyperChat may modify, suspend, discontinue, or change eligibility requirements at its discretion.",
    ],
    [
      "Acceptance",
      "The creator acknowledges they have read, understood, and accepted the terms. Acceptance alone does not grant eligibility: access also requires the creator to have been approved by HyperChat. Access may later be revoked.",
    ],
  ],
};

const day = (iso: string) =>
  new Date(iso).toLocaleDateString("en-IN", {
    day: "numeric",
    month: "long",
    year: "numeric",
    timeZone: "Asia/Kolkata",
  });

export function SoundboardTermsPanel({
  creator,
  terms,
  onRead,
}: {
  creator: CreatorRef;
  terms: SoundboardTerms;
  onRead: () => void; // read the terms and board again
}) {
  const box = useId();
  const busy = useRef(false);
  const [pending, setPending] = useState(false);
  const [ticked, setTicked] = useState(false);
  const [problem, setProblem] = useState<Outcome>(null);
  const text = TERMS_TEXT[terms.current_version];

  async function accept() {
    if (busy.current) return;
    busy.current = true;
    setPending(true);
    setProblem(null);
    const r = await creatorApi.acceptSoundboardTerms(creator.id, terms.current_version);
    busy.current = false;
    setPending(false);
    setTicked(false);
    if (!r.ok) setProblem(failure(r));
    onRead(); // whatever the answer, what is shown next is what the server says
  }

  if (!text)
    return (
      <p className="text-sm text-muted-foreground">
        The current terms (version {terms.current_version}) cannot be shown here yet, so they cannot be
        accepted here.
      </p>
    );
  return (
    <section aria-labelledby={`${box}-terms`} className="max-w-2xl space-y-3 text-sm">
      <h3 id={`${box}-terms`} className="font-semibold">
        Custom Soundboard Terms and Conditions (version {terms.current_version})
      </h3>
      <ol className="list-decimal space-y-2 pl-5">
        {text.map(([title, body]) => (
          <li key={title}>
            <span className="font-medium">{title}.</span> {body}
          </li>
        ))}
      </ol>
      <p>
        Accepting these terms does not by itself give you the Custom Soundboard: HyperChat must also have
        approved you for it.
      </p>
      {terms.accepted && terms.accepted_at ? (
        <p>Accepted on {day(terms.accepted_at)}.</p>
      ) : terms.can_accept ? (
        <div className="space-y-2">
          <label htmlFor={box} className="flex items-start gap-2">
            <input
              id={box}
              type="checkbox"
              className="mt-1"
              checked={ticked}
              onChange={(e) => setTicked(e.target.checked)}
            />
            I have read and accept these terms.
          </label>
          <Button type="button" size="sm" disabled={!ticked || pending} onClick={() => void accept()}>
            Accept the terms
          </Button>
        </div>
      ) : (
        <p className="text-muted-foreground">Only the creator page&apos;s owner can accept these terms.</p>
      )}
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
    </section>
  );
}
