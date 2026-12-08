"use client";

import { Alert, Button } from "@hyperchat/ui";
import Link from "next/link";
import { useEffect, useId, useRef, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { usePublicOrigin } from "../../../components/public-origin";
import { creatorApi, type Checklist, type CreatorRef, type KycStatus } from "./creator-api";

/** The checklist's conditions (backend/app/onboarding/checklist.py CONDITIONS), in the creator's words. */
const CONDITION_LABELS: Record<string, string> = {
  application_approved: "Application approved",
  invitation_accepted: "Invitation accepted",
  ownership_confirmed: "Account ownership confirmed",
  kyc_approved: "Identity verified",
  pan_policy: "Verified with a PAN card",
  profile_picture: "Profile picture",
  background: "Background image",
  no_restriction: "No restriction on the account",
  razorpay_account: "Payment account ready",
  lifecycle_eligible: "Ready to go live",
};
const STATE_LABELS: Record<string, string> = {
  ok: "Done",
  missing: "To do",
  set: "Uploaded, upload again to validate",
  payout_hold: "Done, payouts on hold",
  blocked: "Blocked: contact support",
};

/** Loads the creators the user can open; one is chosen at a time (a switcher only when there are several). */
export function CreatorHome() {
  const [creators, setCreators] = useState<CreatorRef[] | null>(null);
  const [chosen, setChosen] = useState<string | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  const switcher = useId();

  useEffect(() => {
    let live = true;
    void creatorApi.creators().then((r) => {
      if (!live) return;
      if (!r.ok) return setProblem(failure(r));
      setCreators(r.data.streamers);
    });
    return () => {
      live = false;
    };
  }, []);

  if (problem) return <Alert tone={problem.tone}>{problem.text}</Alert>;
  if (!creators) return <p className="text-muted-foreground">Loading your creator pages…</p>;
  if (!creators.length) return <Alert>This account has no creator page yet.</Alert>;
  const current = creators.find((c) => c.id === chosen) ?? creators[0]!;
  return (
    <div className="space-y-8">
      {creators.length > 1 && (
        <div className="flex flex-col gap-1">
          <label htmlFor={switcher} className="text-sm font-medium">
            Creator page
          </label>
          <select
            id={switcher}
            value={current.id}
            onChange={(e) => setChosen(e.target.value)}
            className="h-10 max-w-xs rounded-md border border-border bg-background px-3"
          >
            {creators.map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}
              </option>
            ))}
          </select>
        </div>
      )}
      {/* A fresh state per creator: never the last one's rows under a new name. */}
      <OnboardingChecklist key={current.id} creator={current} />
      <TermsCard />
      <KycCard />
    </div>
  );
}

/** Read only: what still stands between the creator and a live page. Nothing here activates anything. */
export function OnboardingChecklist({ creator }: { creator: CreatorRef }) {
  const [entry, setEntry] = useState<Checklist | null | undefined>(undefined);
  const [problem, setProblem] = useState<Outcome>(null);

  useEffect(() => {
    let live = true;
    void creatorApi.onboarding().then((r) => {
      if (!live) return;
      // 403: a creator account that is not its owner or linked account has no checklist; nothing to show.
      if (!r.ok)
        return r.error.kind === "http" && r.error.status === 403 ? setEntry(null) : setProblem(failure(r));
      setEntry(r.data.creators.find((c) => c.streamer_id === creator.id) ?? null);
    });
    return () => {
      live = false;
    };
  }, [creator.id]);

  if (problem) return <Alert tone={problem.tone}>{problem.text}</Alert>;
  if (entry === undefined) return <p className="text-muted-foreground">Loading your setup…</p>;
  if (entry === null || entry.status === "active") return null;
  const open = entry.conditions.filter((c) => c.blocking).length;
  return (
    <section aria-labelledby="setup-heading" className="space-y-3">
      <h2 id="setup-heading" className="text-lg font-semibold">
        Set up {creator.name}
      </h2>
      <p className="text-sm text-muted-foreground">
        {open === 0
          ? "Everything is in place."
          : `${open} step${open === 1 ? "" : "s"} left before your page goes live.`}
      </p>
      <ul className="divide-y divide-border rounded-md border border-border">
        {entry.conditions.map((row) => (
          <li key={row.condition} className="flex items-center justify-between gap-4 px-4 py-2 text-sm">
            <span>{CONDITION_LABELS[row.condition] ?? row.condition}</span>
            <span className={row.blocking ? "font-medium" : "text-muted-foreground"}>
              {STATE_LABELS[row.state] ?? row.state}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

/**
 * W-3 (owner 2026-12-08): the website's Creator Terms and Privacy are the canonical policies. This card links to them
 * by the public host's full address and records acceptance of the version the API names; V2 never shows its own copy.
 */
export function TermsCard() {
  const home = usePublicOrigin();
  const [terms, setTerms] = useState<{
    current_version: string;
    accepted: boolean;
    is_admin: boolean;
  } | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  const [agreed, setAgreed] = useState(false);
  const [pending, setPending] = useState(false);
  const box = useId();

  const [asked, setAsked] = useState(0); // asking again after a 409 (a newer version) reloads the terms
  useEffect(() => {
    let live = true;
    void creatorApi.terms().then((r) => live && (r.ok ? setTerms(r.data) : setProblem(failure(r))));
    return () => {
      live = false;
    };
  }, [asked]);

  async function accept() {
    if (!terms || pending) return;
    setPending(true);
    setProblem(null);
    const r = await creatorApi.acceptTerms(terms.current_version);
    setPending(false);
    if (r.ok) return setTerms({ ...terms, accepted: true });
    setProblem(failure(r));
    if (!r.ok && r.error.kind === "http" && r.error.status === 409) setAsked((n) => n + 1); // a newer version
  }

  if (!terms) return problem ? <Alert tone={problem.tone}>{problem.text}</Alert> : null;
  if (terms.is_admin) return null;
  return (
    <section aria-labelledby="terms-heading" className="max-w-xl space-y-3">
      <h2 id="terms-heading" className="text-lg font-semibold">
        Creator Terms
      </h2>
      {home === null ? (
        <Alert>
          The terms cannot be opened from this address. Please use your HyperChat dashboard address.
        </Alert>
      ) : (
        <ul className="flex flex-wrap gap-x-4 text-sm">
          <li>
            <a href={`${home}/terms-and-conditions`} target="_blank" rel="noopener" className="underline">
              Creator Terms
            </a>
          </li>
          <li>
            <a href={`${home}/privacy-policy`} target="_blank" rel="noopener" className="underline">
              Privacy
            </a>
          </li>
        </ul>
      )}
      {terms.accepted ? (
        <p className="text-sm text-muted-foreground">Accepted (version {terms.current_version}).</p>
      ) : (
        home !== null && (
          <div className="space-y-3">
            <label htmlFor={box} className="flex items-center gap-2 text-sm">
              <input
                id={box}
                type="checkbox"
                checked={agreed}
                onChange={(e) => setAgreed(e.target.checked)}
              />
              I accept the Creator Terms (version {terms.current_version})
            </label>
            <Button
              type="button"
              disabled={!agreed || pending}
              aria-busy={pending}
              onClick={() => void accept()}
            >
              Accept
            </Button>
          </div>
        )
      )}
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
    </section>
  );
}

const KYC_STATES: Record<string, string> = {
  none: "Not started.",
  in_progress: "Started, not finished yet.",
  in_review: "Being reviewed. Nothing else is needed from you now.",
  declined: "Declined. You can try again.",
  expired: "Expired. You can try again.",
  not_completed: "Not completed. You can try again.",
  reverification_required: "Needs a new verification.",
  approved: "Verified.",
};

/**
 * Identity verification with Didit (owner only). The PAN notice is the API's own text, confirmed before the redirect
 * (POST /me/kyc/pan-acknowledgement, valid 60 minutes); the provider's page is the URL the API answers with.
 */
export function KycCard() {
  const [kyc, setKyc] = useState<KycStatus | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  const [agreed, setAgreed] = useState(false);
  const [pending, setPending] = useState(false);
  const busy = useRef(false); // one start at a time, even from two clicks in one tick
  const box = useId();

  useEffect(() => {
    void creatorApi.kyc().then((r) => (r.ok ? setKyc(r.data) : setProblem(failure(r))));
  }, []);

  async function start() {
    if (busy.current || !kyc) return;
    busy.current = true;
    setPending(true);
    setProblem(null);
    let leaving = false;
    try {
      if (!kyc.pan_acknowledgement.current) {
        const ack = await creatorApi.acknowledgePan();
        if (!ack.ok) return setProblem(failure(ack));
      }
      const r = await creatorApi.startKyc();
      if (!r.ok) return setProblem(failure(r));
      if (!/^https:\/\//i.test(r.data.url)) {
        return setProblem({ tone: "error", text: "Verification could not be started. Please try again." });
      }
      leaving = true;
      window.location.assign(r.data.url); // Didit returns to this host's /kyc/return
    } finally {
      if (!leaving) {
        busy.current = false;
        setPending(false);
      }
    }
  }

  if (!kyc) return problem ? <Alert tone={problem.tone}>{problem.text}</Alert> : null;
  if (!kyc.owns_creator) return null; // only a creator's owner verifies here
  return (
    <section aria-labelledby="kyc-heading" className="max-w-xl space-y-3">
      <h2 id="kyc-heading" className="text-lg font-semibold">
        Identity verification
      </h2>
      <p className="text-sm">{KYC_STATES[kyc.state] ?? kyc.state}</p>
      {kyc.payout_hold.held && (
        <Alert>Your payouts are on hold. Contact support to have the hold reviewed.</Alert>
      )}
      {!kyc.available && (
        <Alert>Identity verification is unavailable right now. Please try again later.</Alert>
      )}
      {kyc.can_start && (
        <div className="space-y-3">
          <label htmlFor={box} className="flex items-start gap-2 text-sm">
            <input
              id={box}
              type="checkbox"
              className="mt-1"
              checked={agreed || kyc.pan_acknowledgement.current}
              disabled={kyc.pan_acknowledgement.current}
              onChange={(e) => setAgreed(e.target.checked)}
            />
            {kyc.pan_acknowledgement.text}
          </label>
          <Button
            type="button"
            disabled={pending || !(agreed || kyc.pan_acknowledgement.current)}
            aria-busy={pending}
            onClick={() => void start()}
          >
            {pending ? "Opening verification…" : "Verify my identity"}
          </Button>
        </div>
      )}
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
    </section>
  );
}

/** dashboard host /kyc/return: Didit sends the creator back here; it only reads the state, it never decides it. */
export function KycReturn() {
  const [kyc, setKyc] = useState<KycStatus | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  useEffect(() => {
    void creatorApi.kyc().then((r) => (r.ok ? setKyc(r.data) : setProblem(failure(r))));
  }, []);
  return (
    <main className="mx-auto max-w-xl space-y-4 px-4 py-12">
      <h1 className="text-2xl font-semibold">Identity verification</h1>
      <div aria-live="polite">
        {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
        {!problem && !kyc && <p className="text-muted-foreground">Checking your verification…</p>}
        {kyc && (
          <p>
            {kyc.state === "in_progress"
              ? "Thanks. Your result can take a few minutes to arrive."
              : (KYC_STATES[kyc.state] ?? kyc.state)}
          </p>
        )}
      </div>
      <Link href="/" className="underline">
        Back to your dashboard
      </Link>
    </main>
  );
}
