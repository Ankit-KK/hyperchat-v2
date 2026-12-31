"use client";

import type { SignedIn } from "@hyperchat/api-client";
import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useCallback, useEffect, useId, useMemo, useState, type FormEvent } from "react";
import { adminApi } from "../lib/api";
import { registerPasskey, verifySession } from "../lib/stepup";
import { Applications, when, type Ctx } from "./applications";
import { Creators } from "./creators";
import { Invites } from "./invites";
import { Onboarding } from "./onboarding";
import { Kyc } from "./kyc";
import { AlertDeliveryBanner } from "./alert-delivery-banner";
import { Operations } from "./operations";
import { Invoices } from "./invoices";
import { Partners } from "./partners";
import { Settlements } from "./settlements";
import { Users } from "./users";

/**
 * The admin host's first slice (phase 5): sign-in, sign-out, the session, passkeys and the session's assurance. Fails
 * closed: no administration content without a live session, the admin role, a readable MFA status and the assurance
 * the API asks for (mfa_required). The API checks every request again; nothing here authorizes anything.
 */
type Status = {
  enforcement: string;
  aal: number;
  mfa_required: boolean;
  verifier: string;
  credentials: { fingerprint: string; status: string }[] | null;
};
type State =
  | { kind: "loading" }
  | { kind: "signedOut"; note?: string }
  | { kind: "notAdmin"; user: SignedIn["user"] }
  | { kind: "problem"; text: string }
  | { kind: "admin"; user: SignedIn["user"]; status: Status | null; problem: string | null };

export function AdminShell({ credentials }: { credentials?: CredentialsContainer }) {
  const [state, setState] = useState<State>({ kind: "loading" });
  const [signingOut, setSigningOut] = useState(false);
  const [signOutProblem, setSignOutProblem] = useState<string | null>(null);

  const load = useCallback(async (note?: string) => {
    const session = await adminApi.session();
    if (!session.ok)
      return setState(
        session.error.kind === "unauthorized"
          ? { kind: "signedOut", note }
          : { kind: "problem", text: session.error.error },
      );
    const user = session.data.user;
    if (user.role !== "admin") return setState({ kind: "notAdmin", user });
    const status = await adminApi.get("/api/v1/auth/mfa/status");
    if (!status.ok) return setState({ kind: "admin", user, status: null, problem: status.error.error }); // no content (fail closed)
    setState({ kind: "admin", user, status: status.data as unknown as Status, problem: null });
  }, []);

  useEffect(() => {
    queueMicrotask(() => void load()); // the state starts as loading; load sets it when the API answers
  }, [load]);

  async function signOut() {
    setSigningOut(true);
    setSignOutProblem(null);
    const r = await adminApi.logout();
    setSigningOut(false);
    if (r.ok || r.error.kind === "unauthorized")
      return setState({ kind: "signedOut", note: "You are signed out." });
    // 503 is how the API says that it did not happen: the open work stays. After anything else it may have happened.
    if (r.error.kind === "http" && r.error.status === 503) return setSignOutProblem(r.error.error);
    setState({ kind: "problem", text: r.error.error });
  }

  return (
    <main className="mx-auto max-w-2xl space-y-6 px-4 py-12">
      <h1 className="text-2xl font-semibold">HyperChat administration</h1>
      <div aria-live="polite" className="space-y-6">
        {state.kind === "loading" && <p className="text-muted-foreground">Checking your session…</p>}
        {state.kind === "problem" && (
          <>
            <Alert tone="error">{state.text}</Alert>
            <Button variant="secondary" onClick={() => void load()}>
              Try again
            </Button>
          </>
        )}
        {state.kind === "signedOut" && <SignIn note={state.note} onSignedIn={() => void load()} />}
        {state.kind === "notAdmin" && (
          <>
            <Alert tone="error">
              {state.user.email} is not an administrator account. Sign in with an administrator account here,
              or sign out of this one on the HyperChat website.
            </Alert>
            {/* no sign-out: the API refuses this site's writes for an account that is not an administrator */}
            <SignIn onSignedIn={() => void load()} />
          </>
        )}
        {state.kind === "admin" && (
          <>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p>Signed in as {state.user.email}.</p>
              <Button variant="secondary" disabled={signingOut} onClick={() => void signOut()}>
                Sign out
              </Button>
            </div>
            {signOutProblem && <Alert tone="error">{signOutProblem}</Alert>}
            {state.problem || !state.status ? (
              <Alert tone="error">
                The passkey status could not be read, so administration stays closed. {state.problem}
              </Alert>
            ) : (
              <>
                <Passkeys
                  status={state.status}
                  admin={state.user.id}
                  credentials={credentials}
                  onChanged={() => void load()}
                />
                {state.status.mfa_required ? (
                  <Alert>Verify with your passkey to open the administration screens.</Alert>
                ) : (
                  <AdminHome
                    admin={state.user.id}
                    enforcement={state.status.enforcement}
                    credentials={credentials}
                    recheck={load}
                  />
                )}
              </>
            )}
          </>
        )}
      </div>
    </main>
  );
}

function SignIn({ note, onSignedIn }: { note?: string; onSignedIn: () => void }) {
  const email = useId();
  const password = useId();
  const [pending, setPending] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const form = new FormData(event.currentTarget);
    setPending(true);
    setProblem(null);
    const r = await adminApi.login(String(form.get("email") ?? ""), String(form.get("password") ?? ""));
    setPending(false);
    if (!r.ok) return setProblem(r.error.error);
    onSignedIn();
  }

  return (
    <form
      method="post"
      onSubmit={(e) => void submit(e)}
      className="max-w-sm space-y-4"
      aria-labelledby="sign-in"
    >
      <h2 id="sign-in" className="text-lg font-semibold">
        Sign in
      </h2>
      {note && <Alert>{note}</Alert>}
      <div className="space-y-1">
        <Label htmlFor={email}>Email</Label>
        <Input id={email} name="email" type="email" autoComplete="username" required />
      </div>
      <div className="space-y-1">
        <Label htmlFor={password}>Password</Label>
        <Input id={password} name="password" type="password" autoComplete="current-password" required />
      </div>
      <Button type="submit" disabled={pending} aria-busy={pending} className="w-full">
        {pending ? "Signing in…" : "Sign in"}
      </Button>
      {problem && <Alert tone="error">{problem}</Alert>}
    </form>
  );
}

type PasskeyDates = {
  fingerprint: string;
  created_at: string | null;
  approved_at: string | null;
  last_used_at: string | null;
  revoked_at: string | null;
};
const passkeyDates = (row: PasskeyDates) =>
  [
    ["Added", row.created_at],
    ["approved", row.approved_at],
    ["last used", row.last_used_at],
    ["revoked", row.revoked_at],
  ]
    .filter((part): part is [string, string] => !!part[1])
    .map(([label, at]) => `${label} ${when(at)}`)
    .join(" · ");

function Passkeys({
  status,
  admin,
  credentials,
  onChanged,
}: {
  status: Status;
  admin: string;
  credentials?: CredentialsContainer;
  onChanged: () => void;
}) {
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<{ tone: "info" | "error"; text: string } | null>(null);
  const active = (status.credentials ?? []).some((c) => c.status === "active");
  // The dates come from /mfa/credentials; the list itself is the status answer's, so a failed read only hides dates.
  const [dates, setDates] = useState<Record<string, PasskeyDates>>({});
  useEffect(() => {
    let live = true;
    void adminApi.get("/api/v1/auth/mfa/credentials").then((r) => {
      if (!live || !r.ok) return;
      const rows = (r.data as unknown as { credentials?: PasskeyDates[] }).credentials ?? [];
      setDates(Object.fromEntries(rows.map((row) => [row.fingerprint, row])));
    });
    return () => {
      live = false;
    };
  }, [status]);

  async function run(kind: "verify" | "register") {
    if (pending) return;
    setPending(true);
    setOutcome(null);
    const r =
      kind === "verify"
        ? await verifySession(adminApi, admin, credentials)
        : await registerPasskey(adminApi, admin, credentials);
    setPending(false);
    if (!r.ok) return setOutcome({ tone: "error", text: r.text });
    setOutcome({
      tone: "info",
      text:
        kind === "verify"
          ? "Verified with your passkey for this session."
          : `Passkey added and waiting for approval. HyperChat's operator approves it after checking this fingerprint with you: ${String(r.data.fingerprint)}.`,
    });
    onChanged();
  }

  return (
    <section aria-labelledby="passkeys" className="space-y-3">
      <h2 id="passkeys" className="text-lg font-semibold">
        Passkeys
      </h2>
      <p className="text-sm text-muted-foreground">
        {status.aal >= 2
          ? "This session is verified with a passkey."
          : "This session is not verified with a passkey."}{" "}
        {status.enforcement === "active"
          ? "Administration needs a verified session."
          : "Passkey enforcement is not switched on yet."}
      </p>
      {status.verifier !== "ok" && <Alert>Passkey verification is not available right now.</Alert>}
      {status.credentials && status.credentials.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border text-sm">
          {status.credentials.map((c) => (
            <li key={c.fingerprint} className="flex justify-between gap-4 px-3 py-2">
              <span>
                <span className="block break-all font-mono text-xs">{c.fingerprint}</span>
                {dates[c.fingerprint] && (
                  <span className="text-xs text-muted-foreground">{passkeyDates(dates[c.fingerprint]!)}</span>
                )}
              </span>
              <span>
                {c.status === "pending"
                  ? "Waiting for approval"
                  : c.status === "active"
                    ? "Active"
                    : "Revoked"}
              </span>
            </li>
          ))}
        </ul>
      )}
      <div className="flex flex-wrap gap-2">
        {active && status.aal < 2 && (
          <Button disabled={pending || status.verifier !== "ok"} onClick={() => void run("verify")}>
            Verify with your passkey
          </Button>
        )}
        <Button
          variant="secondary"
          disabled={pending || status.verifier !== "ok"}
          onClick={() => void run("register")}
        >
          Add a passkey
        </Button>
      </div>
      {outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}
    </section>
  );
}

/**
 * The administration screens (phase 5b: applications and invitations). `recheck` reads the session and the passkey
 * status again: a lost session lands on sign-in, mfa_required on the passkey step, both closing these screens.
 */
type Tab =
  | "applications"
  | "invites"
  | "creators"
  | "onboarding"
  | "users"
  | "kyc"
  | "ops"
  | "settlements"
  | "partners"
  | "invoices";

function AdminHome({
  admin,
  enforcement,
  credentials,
  recheck,
}: {
  admin: string;
  enforcement: string;
  credentials?: CredentialsContainer;
  recheck: () => Promise<void> | void;
}) {
  const [tab, setTab] = useState<Tab>("applications");
  const ctx: Ctx = useMemo(
    () => ({ admin, enforcement, credentials, recheck: () => void recheck() }),
    [admin, enforcement, credentials, recheck],
  );
  return (
    <section aria-labelledby="admin-home" className="space-y-4">
      <h2 id="admin-home" className="sr-only">
        Administration
      </h2>
      <AlertDeliveryBanner ctx={ctx} />
      <nav aria-label="Administration sections">
        <ul className="flex flex-wrap gap-2 border-b border-border">
          {(
            [
              ["applications", "Applications"],
              ["invites", "Invitations"],
              ["creators", "Creators"],
              ["onboarding", "Onboarding"],
              ["users", "Accounts"],
              ["kyc", "KYC"],
              ["ops", "Operations"],
              ["partners", "Partners"],
              ["invoices", "Agency invoices"],
              ["settlements", "Settlements"],
            ] as const
          ).map(([key, label]) => (
            <li key={key}>
              <button
                type="button"
                aria-current={tab === key ? "page" : undefined}
                onClick={() => setTab(key)}
                className={`-mb-px border-b-2 px-3 py-2 text-sm ${tab === key ? "border-primary font-medium" : "border-transparent text-muted-foreground"}`}
              >
                {label}
              </button>
            </li>
          ))}
        </ul>
      </nav>
      {tab === "applications" && <Applications ctx={ctx} />}
      {tab === "invites" && <Invites ctx={ctx} />}
      {tab === "creators" && <Creators ctx={ctx} />}
      {tab === "onboarding" && <Onboarding ctx={ctx} />}
      {tab === "users" && <Users ctx={ctx} />}
      {tab === "kyc" && <Kyc ctx={ctx} />}
      {tab === "ops" && <Operations ctx={ctx} />}
      {tab === "partners" && <Partners ctx={ctx} />}
      {tab === "invoices" && <Invoices ctx={ctx} />}
      {tab === "settlements" && <Settlements ctx={ctx} />}
    </section>
  );
}
