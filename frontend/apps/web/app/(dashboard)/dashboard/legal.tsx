"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { failure } from "../../../components/forms";
import { usePublicOrigin } from "../../../components/public-origin";
import { legalApi, onLegalBlock, type LegalDocument, type LegalStatus } from "./creator-api";
import { KycCard } from "./onboarding";

/**
 * L-B: the legal documents screen in front of the creator dashboard (docs/legal-acceptance.md). GET /me/terms after
 * sign-in; the dashboard opens only when `complete` is true. Every document needing the account's record is listed
 * and never hidden: terms get their own unticked box and button, each notice its own "I have reviewed" button (never
 * consent), one request per document with exactly the version and hash shown. Anything the screen cannot read or show
 * keeps the dashboard closed ("documents unavailable"), with a retry the creator presses. A creator route's 403 later
 * in the session (creator-api.ts onLegalBlock) brings this screen back. Sign-out, the password change
 * (`account`) and KYC (KycCard) stay reachable, and nothing here touches donations, overlays or earnings.
 */
const NAMES: Record<string, string> = {
  creator_terms: "Creator Terms",
  privacy_policy: "Privacy Policy",
  refund_policy: "Cancellation and Refund Policy",
};
const nameOf = (doc: LegalDocument) => NAMES[doc.document_key] ?? doc.document_key;
const UNAVAILABLE =
  "The legal documents are not available right now, so your dashboard cannot open yet. If your page is already " +
  "live, its donations, overlays and earnings are not affected. Please try again later.";

type Shown = LegalDocument & { version: string; sha256: string; public_path: string; effective_at: string };
/** A document this screen can show and record: a current version, a known action and a page on the website. */
const showable = (doc: LegalDocument, home: string | null): doc is Shown =>
  !!doc.version &&
  !!doc.sha256 &&
  !!doc.effective_at &&
  (doc.action === "accepted" || doc.action === "acknowledged") &&
  home !== null &&
  !!doc.public_path &&
  /^\/[A-Za-z0-9/_-]*$/.test(doc.public_path) &&
  !doc.public_path.startsWith("//");

type State =
  | { kind: "loading" }
  | { kind: "open" }
  | { kind: "review"; status: LegalStatus }
  | { kind: "unavailable"; text: string };

export function LegalGate({ children, account }: { children: ReactNode; account?: ReactNode }) {
  const [state, setState] = useState<State>({ kind: "loading" });
  const [note, setNote] = useState<string | null>(null);
  const open = useRef(false);

  /** `blocked`: a creator route just refused, so a `complete` answer is not believed until the creator retries. */
  const apply = useCallback((r: Awaited<ReturnType<typeof legalApi.status>>, blocked: boolean) => {
    if (!r.ok)
      return setState({
        kind: "unavailable",
        text: r.error.kind === "unauthorized" ? String(failure(r)!.text) : UNAVAILABLE,
      });
    if (r.data.complete) {
      if (blocked) return setState({ kind: "unavailable", text: UNAVAILABLE });
      open.current = true;
      return setState({ kind: "open" });
    }
    if (!r.data.documents.some((d) => !d.satisfied))
      return setState({ kind: "unavailable", text: UNAVAILABLE });
    setState({ kind: "review", status: r.data });
  }, []);
  const read = useCallback(
    async (blocked = false) => {
      open.current = false;
      setState({ kind: "loading" });
      apply(await legalApi.status(), blocked);
    },
    [apply],
  );

  useEffect(() => {
    void legalApi.status().then((r) => apply(r, false)); // the state starts as loading
    return onLegalBlock(() => {
      if (!open.current) return; // already on this screen
      setNote("Please review the current legal documents to keep using your dashboard.");
      void read(true);
    });
  }, [apply, read]);

  if (state.kind === "open") return <>{children}</>;
  return (
    <div className="space-y-8">
      {state.kind === "loading" && <p className="text-muted-foreground">Checking the legal documents…</p>}
      {state.kind === "unavailable" && (
        <section aria-labelledby="legal-heading" className="max-w-xl space-y-3">
          <h2 id="legal-heading" className="text-lg font-semibold">
            Legal documents
          </h2>
          <Alert tone="error">{state.text}</Alert>
          <Button type="button" variant="secondary" onClick={() => void read()}>
            Try again
          </Button>
        </section>
      )}
      {state.kind === "review" && (
        <LegalReview
          status={state.status}
          note={note}
          onStatus={(status) => {
            setNote(null);
            if (status.complete) {
              open.current = true;
              setState({ kind: "open" });
            } else setState({ kind: "review", status });
          }}
          onReload={(text) => {
            setNote(text);
            void read();
          }}
        />
      )}
      <KycCard />
      {account}
    </div>
  );
}

function LegalReview({
  status,
  note,
  onStatus,
  onReload,
}: {
  status: LegalStatus;
  note: string | null;
  onStatus: (status: LegalStatus) => void;
  onReload: (note: string) => void;
}) {
  const home = usePublicOrigin();
  const busy = useRef(false); // one record at a time, even from two clicks in one tick
  const [pending, setPending] = useState(false);
  const [problem, setProblem] = useState<{ key: string; text: ReactNode } | null>(null);
  const missing = status.documents.some((d) => !d.satisfied && !showable(d, home));

  async function record(doc: Shown) {
    if (busy.current) return;
    busy.current = true;
    setPending(true);
    setProblem(null);
    const r = await legalApi.record(doc);
    busy.current = false;
    setPending(false);
    if (r.ok) return onStatus(r.data);
    const code = r.error.kind === "http" ? r.error.code : null;
    if (code === "legal_version_mismatch")
      // never sent again: the current version is read and shown instead
      return onReload(
        `The ${nameOf(doc)} changed since it was shown. Please review the current version below.`,
      );
    if (code === "legal_not_published" || code === "legal_registry_unavailable") return onReload(UNAVAILABLE);
    setProblem({ key: doc.document_key, text: failure(r)!.text });
  }

  return (
    <section aria-labelledby="legal-heading" className="max-w-2xl space-y-4">
      <h2 id="legal-heading" className="text-lg font-semibold">
        Review the current legal documents
      </h2>
      <p className="text-sm">
        Before you use your dashboard, please review the documents below. Each person with access to a creator
        page records their own review. If your page is already live, it keeps taking donations, your alerts
        keep playing and your earnings are not affected while you do this.
      </p>
      {note && <Alert>{note}</Alert>}
      {missing && <Alert tone="error">{UNAVAILABLE}</Alert>}
      <ul className="space-y-4">
        {status.documents.map((doc) => (
          <DocumentRow
            key={`${doc.document_key}:${doc.version}:${doc.sha256}`}
            doc={doc}
            home={home}
            pending={pending}
            problem={problem?.key === doc.document_key ? problem.text : null}
            onRecord={(shown) => void record(shown)}
          />
        ))}
      </ul>
    </section>
  );
}

const WRAP = "h-auto min-h-8 whitespace-normal py-1 text-left"; // long document names wrap on a phone

const day = (iso: string) =>
  new Date(iso).toLocaleDateString("en-IN", {
    day: "numeric",
    month: "long",
    year: "numeric",
    timeZone: "Asia/Kolkata",
  });

function DocumentRow({
  doc,
  home,
  pending,
  problem,
  onRecord,
}: {
  doc: LegalDocument;
  home: string | null;
  pending: boolean;
  problem: ReactNode;
  onRecord: (doc: Shown) => void;
}) {
  const box = useId();
  const [ticked, setTicked] = useState(false);
  const name = nameOf(doc);
  const item = "space-y-2 rounded-md border border-border p-4 text-sm";
  if (doc.satisfied)
    return (
      <li className={item}>
        <p className="font-medium">{name}</p>
        <p className="text-muted-foreground">{doc.action === "accepted" ? "Accepted." : "Reviewed."}</p>
      </li>
    );
  if (!showable(doc, home))
    return (
      <li className={item}>
        <p className="font-medium">{name}</p>
        <p>This document is not available right now, so it cannot be reviewed yet.</p>
      </li>
    );
  return (
    <li className={item}>
      <p className="font-medium">{name}</p>
      <p>
        <a href={`${home}${doc.public_path}`} target="_blank" rel="noopener" className="underline">
          Read the {name}
        </a>{" "}
        <span className="text-muted-foreground">
          (version {doc.version}, in effect from {day(doc.effective_at)})
        </span>
      </p>
      {doc.action === "accepted" ? (
        <>
          <label htmlFor={box} className="flex items-start gap-2">
            <input
              id={box}
              type="checkbox"
              className="mt-1"
              checked={ticked}
              onChange={(e) => setTicked(e.target.checked)}
            />
            I have read and accept the {name}, version {doc.version}.
          </label>
          <Button
            type="button"
            size="sm"
            className={WRAP}
            disabled={pending || !ticked}
            onClick={() => onRecord(doc)}
          >
            Accept the {name}
          </Button>
        </>
      ) : (
        <Button
          type="button"
          size="sm"
          className={WRAP}
          variant="secondary"
          disabled={pending}
          onClick={() => onRecord(doc)}
        >
          I have reviewed the {name}
        </Button>
      )}
      {problem && <Alert tone="error">{problem}</Alert>}
    </li>
  );
}
