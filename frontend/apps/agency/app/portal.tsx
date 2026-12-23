"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useCallback, useEffect, useState, type FormEvent } from "react";
import { portalView, type Section } from "../lib/access";
import { agency, onRestricted, type Principal } from "../lib/api";
import { payoutNotice } from "../lib/payouts";
import { ForgotPassword } from "./forgot-password";
import { Invitations } from "./invitations";
import { Invoices } from "./invoices";
import { Profile } from "./profile";
import { Agreements, Creators } from "./roster";
import { AuthFrame, Field, Submit, message, refusal, text, useRead, type Outcome } from "./ui";

type State =
  | { kind: "loading" }
  | { kind: "out"; note: Outcome }
  | { kind: "in"; who: Principal }
  | { kind: "down"; note: Outcome };

const TABS: Record<Section, string> = {
  overview: "Overview",
  creators: "Creators",
  agreements: "Agreements",
  invitations: "Creator invitations",
  invoices: "Invoices",
  profile: "Profile",
};

/** Signed in or not decides everything on the page; the API is asked (GET /agency/auth/session), never assumed. */
export function Portal() {
  const [state, setState] = useState<State>({ kind: "loading" });
  const [tab, setTab] = useState<Section>("overview");
  const apply = useCallback((result: Awaited<ReturnType<typeof agency.session>>) => {
    if (result.ok) setState({ kind: "in", who: result.data });
    else if (result.error.kind === "unauthorized") setState({ kind: "out", note: null });
    else setState({ kind: "down", note: refusal(result) }); // e.g. 503: the portal is not configured
  }, []);
  const check = useCallback(() => agency.session().then(apply), [apply]);
  useEffect(() => {
    let live = true;
    void agency.session().then((result) => live && apply(result));
    return () => {
      live = false;
    };
  }, [apply]);
  useEffect(() => onRestricted(() => void check()), [check]); // access changed mid-session: read it again
  const signedOut = useCallback(
    () => setState({ kind: "out", note: { tone: "info", text: "Your session ended. Sign in again." } }),
    [],
  );

  if (state.kind === "loading") return <Frame>Checking your session…</Frame>;
  if (state.kind === "down")
    return (
      <Frame>
        {message(state.note)}
        <Button variant="secondary" onClick={() => void check()}>
          Try again
        </Button>
      </Frame>
    );
  if (state.kind === "out") return <SignIn note={state.note} onSignedIn={() => void check()} />;
  const { who } = state;
  const view = portalView(who.agency);
  const shown = view.sections.includes(tab) ? tab : view.sections[0]!;
  return (
    <Frame>
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-4">
        <div>
          <p className="font-semibold">{who.agency.name}</p>
          <p className="text-sm text-muted-foreground">
            {who.account.email} · agency {who.agency.status}
          </p>
        </div>
        <SignOut onDone={() => setState({ kind: "out", note: null })} />
      </header>
      <nav aria-label="Portal" className="flex flex-wrap gap-2">
        {view.sections.map((key) => (
          <Button
            key={key}
            variant={shown === key ? "primary" : "ghost"}
            size="sm"
            aria-current={shown === key ? "page" : undefined}
            onClick={() => setTab(key)}
          >
            {TABS[key]}
          </Button>
        ))}
      </nav>
      {view.notice && <Alert>{view.notice}</Alert>}
      {shown === "overview" && <Overview signedOut={signedOut} />}
      {shown === "creators" && <Creators signedOut={signedOut} />}
      {shown === "agreements" && <Agreements signedOut={signedOut} />}
      {shown === "invitations" && <Invitations canInvite={view.canInvite} signedOut={signedOut} />}
      {shown === "profile" && <Profile signedOut={signedOut} />}
      {shown === "invoices" && <Invoices active={view.canSubmit} signedOut={signedOut} />}
    </Frame>
  );
}

function Frame({ children }: { children: React.ReactNode }) {
  return (
    <main className="mx-auto max-w-3xl space-y-6 px-4 py-10">
      <h1 className="text-2xl font-semibold">HyperChat partner portal</h1>
      {children}
    </main>
  );
}

function SignIn({ note, onSignedIn }: { note: Outcome; onSignedIn: () => void }) {
  const [forgot, setForgot] = useState(false);
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(note);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setOutcome(null);
    const form = new FormData(event.currentTarget);
    const result = await agency.login(text(form, "email"), String(form.get("password") ?? ""));
    setPending(false);
    if (result.ok) onSignedIn();
    else setOutcome(refusal(result));
  }
  if (forgot) return <ForgotPassword onBack={() => setForgot(false)} />;
  return (
    <AuthFrame title="Sign in to your agency">
      <form method="post" className="space-y-6" onSubmit={(e) => void submit(e)}>
        <Field label="Email" name="email" type="email" autoComplete="email" required maxLength={254} />
        <Field
          label="Password"
          name="password"
          type="password"
          autoComplete="current-password"
          required
          maxLength={1024}
        />
        <Submit pending={pending}>Sign in</Submit>
        <div aria-live="polite">{message(outcome)}</div>
      </form>
      <Button variant="ghost" size="sm" onClick={() => setForgot(true)}>
        Forgot your password?
      </Button>
      <p className="text-sm text-muted-foreground">
        The agency owner gets an account through the owner invitation HyperChat emails to the agency&apos;s
        contact address.
      </p>
    </AuthFrame>
  );
}

function SignOut({ onDone }: { onDone: () => void }) {
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);
  async function signOut() {
    setPending(true);
    const result = await agency.logout();
    setPending(false);
    if (result.ok || (!result.ok && result.error.kind === "unauthorized")) onDone();
    else setOutcome(refusal(result)); // the session stays: say so rather than pretend
  }
  return (
    <div className="space-y-2">
      <Button variant="secondary" size="sm" disabled={pending} onClick={() => void signOut()}>
        Sign out
      </Button>
      {message(outcome)}
    </div>
  );
}

const INVITATION_LABELS: Record<string, string> = {
  active: "open",
  redeemed: "used",
  closed: "closed",
  expired: "expired",
  revoked: "revoked",
};
const AFFILIATION_LABELS: Record<string, string> = { pending: "pending", active: "active", closed: "closed" };

function Counts({
  title,
  counts,
  labels,
}: {
  title: string;
  counts: Record<string, number>;
  labels: Record<string, string>;
}) {
  const rows = Object.entries(counts).filter(([key]) => key !== "total");
  return (
    <section className="space-y-2">
      <h2 className="font-semibold">
        {title}: {counts.total ?? 0}
      </h2>
      <ul className="grid grid-cols-2 gap-2 text-sm sm:grid-cols-5">
        {rows.map(([key, n]) => (
          <li key={key} className="rounded-md border border-border p-2">
            {labels[key] ?? key}: {n}
          </li>
        ))}
      </ul>
    </section>
  );
}

function Overview({ signedOut }: { signedOut: () => void }) {
  const { data, failed } = useRead(agency.dashboard, signedOut);
  if (failed) return message(failed);
  if (!data) return <p>Loading…</p>;
  return (
    <div className="space-y-6">
      <Counts title="Creator invitations" counts={data.invitations} labels={INVITATION_LABELS} />
      <Counts title="Creator partnerships" counts={data.affiliations} labels={AFFILIATION_LABELS} />
      {payoutNotice(data.payouts) && (
        <section aria-label="Payments" className="space-y-1">
          <h2 className="text-lg font-semibold">Payments</h2>
          <p className="text-sm">{payoutNotice(data.payouts)}</p>
        </section>
      )}
      <Alert>
        Counts only. The portal never shows a creator&apos;s identity, donations or earnings, and no
        partnership can become active until HyperChat&apos;s identity check is built.
      </Alert>
    </div>
  );
}
