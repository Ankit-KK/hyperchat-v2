"use client";

import { Alert, Button, Check, Copy, Input } from "@hyperchat/ui";
import Link from "next/link";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { usePublicOrigin } from "../../../components/public-origin";
import {
  creatorApi,
  type Checklist,
  type ChecklistRow,
  type CreatorAgency,
  type CreatorRef,
  type KycStatus,
} from "./creator-api";
import { EndPartnership } from "./end-partnership";
import { Images } from "./images";
import { Interactions } from "./interactions";
import { Moderation } from "./moderation";
import { ObsLinksView, forgetGoogleConfirmResult, googleConfirmResult, googleConfirmUrl } from "./obs-links";
import { SettingsView } from "./settings";
import { SoundboardView } from "./soundboard";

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
  legal_accepted: "Legal documents reviewed",
};
const DONE: Record<string, string> = { ok: "Done", payout_hold: "Done, payouts on hold" };
const OURS = "Only HyperChat can do this";
const SUPPORT = "Contact support";
const PART = "Part of the identity check";
const YOURS = "Your step";
const AGAIN = "Uploaded, upload again to validate";
/** Only the owner's own identity check and legal records count: a linked account cannot do these. */
const OWNER_ONLY = "The owner's step";
/**
 * Whose turn an open step is, by condition, state and detail (checklist.py evaluate). Anything not listed is only
 * "Open": the page never guesses who acts, and never shows a code. A restriction's reason is not named.
 */
const TURNS: Record<string, string> = {
  "application_approved/missing/submitted": OURS,
  "application_approved/missing/legacy_unreviewed": OURS,
  "application_approved/missing/no_application": OURS,
  "application_approved/missing/rejected": SUPPORT,
  "invitation_accepted/missing/pending": "Not accepted yet",
  "invitation_accepted/missing/expired": OURS,
  "invitation_accepted/missing/revoked": OURS,
  "invitation_accepted/missing/no_invitation": OURS,
  "ownership_confirmed/missing/owner_not_invitee": OURS,
  "ownership_confirmed/missing/owner_inactive": SUPPORT,
  "ownership_confirmed/missing/no_owner": SUPPORT,
  "kyc_approved/missing/owner_kyc_required": OWNER_ONLY,
  "kyc_approved/missing/no_owner": SUPPORT,
  "pan_policy/missing/kyc_not_approved": PART,
  "pan_policy/missing/pan_evidence_not_recorded": SUPPORT,
  "profile_picture/missing/null": YOURS,
  "profile_picture/missing/legacy_path": YOURS,
  "profile_picture/set/validation_not_recorded": AGAIN,
  "background/missing/null": YOURS,
  "background/missing/legacy_path": YOURS,
  "background/set/validation_not_recorded": AGAIN,
  "no_restriction/blocked/open_restriction": SUPPORT,
  "razorpay_account/missing/account_not_configured": OURS,
  "lifecycle_eligible/blocked/restricted": SUPPORT,
  "lifecycle_eligible/blocked/no_owner": SUPPORT,
  "lifecycle_eligible/blocked/kyc_required": PART,
  "legal_accepted/missing/legal_acceptance_required": OWNER_ONLY,
  "legal_accepted/missing/no_owner": SUPPORT,
};
function turnOf({ condition, state, detail }: ChecklistRow, owner: boolean, inReview: boolean): string {
  const turn = DONE[state] ?? TURNS[`${condition}/${state}/${detail}`] ?? "Open";
  if (turn !== OWNER_ONLY || !owner) return turn;
  return condition === "kyc_approved" && inReview ? "Being reviewed" : YOURS;
}

type Section =
  "setup" | "interactions" | "moderation" | "obs" | "soundboard" | "images" | "settings" | "account";
const SECTIONS: [Section, string][] = [
  ["setup", "Setup"],
  ["interactions", "Interactions"],
  ["moderation", "Moderation"],
  ["obs", "OBS"],
  ["soundboard", "Soundboard"],
  ["images", "Images"],
  ["settings", "Settings"],
  ["account", "Account"],
];

/**
 * Loads the creators the user can open; one is chosen at a time (a switcher only when there are several).
 * `account`: the signed-in person's Account section (sign-out, password), the last section in the navigation and
 * shown only when chosen; while the creator pages load, fail or do not exist there is no navigation, so it is shown
 * below that message, and sign-out is always reachable. It does not depend on the chosen creator.
 */
export function CreatorHome({ account, creators: given }: { account?: ReactNode; creators?: CreatorRef[] }) {
  const [creators, setCreators] = useState<CreatorRef[] | null>(given ?? null);
  const [chosen, setChosen] = useState<string | null>(null);
  const [confirmed] = useState(googleConfirmResult); // back from Google: open where the link was asked for
  const [section, setSection] = useState<Section>(confirmed ? "obs" : "setup");
  const [problem, setProblem] = useState<Outcome>(null);
  const switcher = useId();
  const imagesTab = useRef<HTMLButtonElement>(null);

  useEffect(forgetGoogleConfirmResult, []);
  useEffect(() => {
    if (given) return; // the legal screen's list: only the creators it decided on are shown
    let live = true;
    void creatorApi.creators().then((r) => {
      if (!live) return;
      if (!r.ok) return setProblem(failure(r));
      setCreators(r.data.streamers);
    });
    return () => {
      live = false;
    };
  }, [given]);

  const alone = (message: ReactNode) => (
    <div className="space-y-8">
      {message}
      {account}
    </div>
  );
  if (problem) return alone(<Alert tone={problem.tone}>{problem.text}</Alert>);
  if (!creators) return alone(<p className="text-muted-foreground">Loading your creator pages…</p>);
  if (!creators.length) return alone(<Alert>This account has no creator page yet.</Alert>);
  const current = creators.find((c) => c.id === chosen) ?? creators[0]!;
  return (
    <div className="space-y-8">
      {creators.length > 1 && section !== "account" && (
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
      <nav aria-label="Dashboard sections">
        <ul className="flex flex-wrap gap-2 border-b border-border">
          {SECTIONS.map(([key, label]) => (
            <li key={key}>
              <button
                type="button"
                ref={key === "images" ? imagesTab : undefined}
                aria-current={section === key ? "page" : undefined}
                onClick={() => setSection(key)}
                className={`-mb-px border-b-2 px-3 py-2 text-sm ${section === key ? "border-primary font-medium" : "border-transparent text-muted-foreground hover:text-foreground"}`}
              >
                {label}
              </button>
            </li>
          ))}
        </ul>
      </nav>
      {/* Keyed by creator: a fresh state per creator, never the last one's rows under a new name. */}
      {section === "setup" && (
        <div key={current.id} className="space-y-8">
          <PageLink creator={current} />
          <OnboardingChecklist
            creator={current}
            onOpenImages={() => {
              setSection("images");
              imagesTab.current?.focus(); // the pressed button is gone with its section
            }}
          />
          <AgencyCard creator={current} />
          <PoliciesCard />
          <KycCard />
        </div>
      )}
      {section === "interactions" && <Interactions key={current.id} creator={current} />}
      {section === "moderation" && <Moderation key={current.id} creator={current} />}
      {section === "obs" && confirmed && (
        <div className="space-y-2">
          <Alert tone={confirmed.tone}>{confirmed.text}</Alert>
          {confirmed.stale && (
            <a className="text-sm underline" href={googleConfirmUrl(current.id)}>
              Confirm with Google again for {current.name}
            </a>
          )}
        </div>
      )}
      {section === "obs" && <ObsLinksView key={current.id} creator={current} />}
      {section === "soundboard" && <SoundboardView key={current.id} creator={current} />}
      {section === "images" && <Images key={current.id} creator={current} />}
      {section === "settings" && <SettingsView key={current.id} creator={current} />}
      {section === "account" && account}
    </div>
  );
}

/**
 * The creator's own page address, to copy (the website's CreatorShare at 57a072f119, row C10, adapted): built only
 * from the public address this host is configured with (PublicOriginProvider), so DEV never hands out a live link;
 * nothing is shown on a host with no public address. Clipboard refused: the address is shown to select and copy.
 * The OBS links keep their own copy code (they are secret); this one is public.
 */
export function PageLink({ creator }: { creator: CreatorRef }) {
  const home = usePublicOrigin();
  const [state, setState] = useState<"idle" | "copied" | "manual">("idle");
  const fieldId = useId();
  if (!home) return null;
  const url = `${home}/${creator.slug}`;
  async function copy() {
    try {
      await navigator.clipboard.writeText(url);
      setState("copied");
    } catch {
      setState("manual");
    }
  }
  return (
    <section
      aria-labelledby="page-link-heading"
      className="flex flex-wrap items-center justify-between gap-3 rounded-[10px] border border-border/70 px-4 py-3"
    >
      <div className="min-w-0 space-y-0.5">
        <h2 id="page-link-heading" className="text-sm font-medium">
          Your page link
        </h2>
        <p className="break-all text-sm text-muted-foreground">{url.replace(/^https?:\/\//, "")}</p>
      </div>
      <Button
        type="button"
        variant="secondary"
        onClick={() => void copy()}
        aria-label={
          state === "copied"
            ? `Copied: link to ${creator.name}'s page`
            : `Copy link to ${creator.name}'s page`
        }
      >
        <span aria-hidden="true" className="mr-2 inline-flex">
          {state === "copied" ? <Check size={16} /> : <Copy size={16} />}
        </span>
        {state === "copied" ? "Copied" : "Copy link"}
      </Button>
      <p role="status" className="sr-only">
        {state === "copied" ? `Link to ${creator.name}'s page copied.` : ""}
      </p>
      {state === "manual" && (
        <div className="w-full space-y-1">
          <label htmlFor={fieldId} className="text-sm">
            Copying is not available here. Select and copy the page link:
          </label>
          <Input id={fieldId} readOnly value={url} onFocus={(e) => e.currentTarget.select()} />
        </div>
      )}
    </section>
  );
}

/** Read only: what still stands between the creator and a live page. Nothing here activates anything. */
export function OnboardingChecklist({
  creator,
  onOpenImages,
}: {
  creator: CreatorRef;
  onOpenImages: () => void;
}) {
  const [owner, setOwner] = useState(false);
  const [inReview, setInReview] = useState(false);
  const [entry, setEntry] = useState<Checklist | null | undefined>(undefined);
  const [problem, setProblem] = useState<Outcome>(null);

  useEffect(() => {
    let live = true;
    void creatorApi.onboarding().then(async (r) => {
      if (!live) return;
      // 403: a creator account that is not its owner or linked account has no checklist; nothing to show.
      if (!r.ok)
        return r.error.kind === "http" && r.error.status === 403 ? setEntry(null) : setProblem(failure(r));
      const found = r.data.creators.find((c) => c.streamer_id === creator.id) ?? null;
      if (found && found.status !== "active") {
        // Per creator: an account can own one and be linked to another. Not known: the step stays "the owner's".
        // The checklist does not tell a check being reviewed from one not started; the account's own state does.
        const [via, kyc] = await Promise.all([creatorApi.access(creator.id), creatorApi.kyc()]);
        if (!live) return;
        setInReview(kyc.ok && kyc.data.state === "in_review");
        setOwner(via.ok && via.data.access === "owner");
      }
      setEntry(found);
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
        {open > 0
          ? `${open} step${open === 1 ? "" : "s"} left before your page goes live.`
          : entry.ready_for_activation
            ? "Everything is in place."
            : // The activation rule can still refuse for reasons that are not rows (or an admin activates this page).
              "Your steps are done. HyperChat still has to activate your page."}
      </p>
      {/* The website's numbered steps (CreatorOnboarding at 57a072f119, row A4), visual design only: the rows and
          their order and states are the server's checklist; the number is decorative (the list already numbers them). */}
      <ol className="divide-y divide-border/70 rounded-[10px] border border-border/70">
        {entry.conditions.map((row, i) => {
          const turn = turnOf(row, owner, inReview);
          return (
            <li
              key={row.condition}
              className="grid grid-cols-[2.25rem_minmax(0,1fr)] items-center gap-x-3 gap-y-1 px-4 py-3 text-sm sm:grid-cols-[2.75rem_minmax(0,1fr)_auto]"
            >
              <span
                aria-hidden="true"
                className={`font-display text-2xl tabular-nums ${row.blocking ? "text-primary" : "text-muted-foreground"}`}
              >
                {String(i + 1).padStart(2, "0")}
              </span>
              <span className={row.blocking ? "font-medium" : "text-muted-foreground"}>
                {CONDITION_LABELS[row.condition] ?? "Another step"}
                {row.condition === "kyc_approved" && turn === YOURS && (
                  <a href="#kyc-heading" className="ml-2 font-normal underline">
                    Go to the identity check
                  </a>
                )}
                {["profile_picture", "background"].includes(row.condition) &&
                  [YOURS, AGAIN].includes(turn) && (
                    <button type="button" onClick={onOpenImages} className="ml-2 font-normal underline">
                      Open Images
                    </button>
                  )}
              </span>
              <span
                className={`col-start-2 inline-flex w-fit items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs sm:col-start-3 ${row.blocking ? "border-primary/70 text-foreground" : "border-border/70 text-muted-foreground"}`}
              >
                {row.state in DONE && <Check size={13} aria-hidden="true" />}
                {turn}
              </span>
            </li>
          );
        })}
      </ol>
    </section>
  );
}

const AGENCY_STATES: Record<string, string> = {
  pending: "Being reviewed",
  active: "Active",
  closed: "Closed with the agency",
  terminated: "Ended by HyperChat",
};
const agencyDay = (iso: string) =>
  new Date(iso).toLocaleDateString("en-IN", {
    day: "numeric",
    month: "long",
    year: "numeric",
    timeZone: "Asia/Kolkata",
  });

/** Nothing is shown for a creator who did not join through an agency. */
export function AgencyCard({ creator }: { creator: CreatorRef }) {
  const [agency, setAgency] = useState<CreatorAgency["partnership"]>(null);
  const [problem, setProblem] = useState<Outcome>(null);

  useEffect(() => {
    let live = true;
    void creatorApi.agency(creator.id).then((r) => {
      if (!live) return;
      if (!r.ok) return setProblem(failure(r));
      setAgency(r.data.partnership);
    });
    return () => {
      live = false;
    };
  }, [creator.id]);

  if (problem) return <Alert tone={problem.tone}>{problem.text}</Alert>;
  if (!agency) return null;
  return (
    <section aria-labelledby="agency-heading" className="max-w-xl space-y-1">
      <h2 id="agency-heading" className="text-lg font-semibold">
        Your agency
      </h2>
      <p className="text-sm">
        {agency.agency_name} · {AGENCY_STATES[agency.status] ?? agency.status}
      </p>
      <p className="text-sm text-muted-foreground">
        You accepted the partnership on {agencyDay(agency.accepted_at)}.
        {agency.terminated_at ? ` It ended on ${agencyDay(agency.terminated_at)}.` : ""}
      </p>
      {(agency.status === "pending" || agency.status === "active") && (
        <EndPartnership creator={creator} day={agencyDay} />
      )}
    </section>
  );
}

/**
 * W-3 (owner 2026-12-08): the website's Creator Terms and Privacy are the canonical policies; this card links to them
 * by the public host's full address and V2 never shows its own copy. The account's own records of them are taken by
 * the legal screen in front of the dashboard (legal.tsx, migration 0091), never here.
 */
export function PoliciesCard() {
  const home = usePublicOrigin();
  if (home === null) return null; // an unmapped host: no link to a page this host may not reach
  return (
    <section aria-labelledby="policies-heading" className="max-w-xl space-y-2">
      <h2 id="policies-heading" className="text-lg font-semibold">
        Creator Terms and Privacy
      </h2>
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
      // Always a fresh acknowledgement: `current` also counts one already bound to an earlier session, and a new
      // session needs an unbound one (the API answers 409 pan_acknowledgement_required otherwise).
      const ack = await creatorApi.acknowledgePan();
      if (!ack.ok) return setProblem(failure(ack));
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
              checked={agreed}
              onChange={(e) => setAgreed(e.target.checked)}
            />
            {kyc.pan_acknowledgement.text}
          </label>
          <Button
            type="button"
            disabled={pending || !agreed}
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
