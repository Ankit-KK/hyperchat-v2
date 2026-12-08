"use client";

import type { SignedIn } from "@hyperchat/api-client";
import { Alert, Button } from "@hyperchat/ui";
import { useEffect, useState } from "react";
import { Field, SubmitButton, failure, text, useSubmit } from "../../../components/forms";
import { browserApi } from "../../../lib/browser-api";
import { siblingOrigin } from "../../../lib/hosts";
import { LegalGate } from "./legal";
import { LegalGate } from "./legal";
import { CreatorHome } from "./onboarding";

type State =
  | { kind: "loading" }
  | { kind: "signedIn"; user: SignedIn["user"] }
  | { kind: "signedOut" }
  | { kind: "error"; message: string };

/** The auth host's sign-in page, returning here afterwards; null on a host with no auth twin. */
function signInUrl(): string | null {
  const auth = siblingOrigin(window.location.origin, "auth");
  if (!auth) return null;
  const here = window.location.pathname + window.location.search;
  return `${auth}/?next=${encodeURIComponent(here)}`;
}

/**
 * dashboard. host: the session bootstrap (GET /auth/session). Signed out goes to the auth host and comes back.
 * Frontend checks are user experience, never authorization: every dashboard API call is checked by the API.
 */
export default function DashboardShell() {
  const [state, setState] = useState<State>({ kind: "loading" });

  useEffect(() => {
    let live = true;
    browserApi.session().then((result) => {
      if (!live) return;
      if (result.ok) setState({ kind: "signedIn", user: result.data.user });
      else if (result.error.kind === "unauthorized") {
        const url = signInUrl();
        if (url) window.location.assign(url);
        setState({ kind: "signedOut" });
      } else setState({ kind: "error", message: result.error.error });
    });
    return () => {
      live = false;
    };
  }, []);

  const [signOutError, setSignOutError] = useState<string | null>(null);

  async function signOut(all: boolean) {
    setSignOutError(null);
    const result = await browserApi.logout(all);
    // Only a finished sign-out (or a session that had already ended) counts: otherwise the session is still live.
    if (!result.ok && result.error.kind !== "unauthorized") {
      setSignOutError(`Sign-out did not complete: ${result.error.error}`);
      return;
    }
    const url = signInUrl();
    if (url) window.location.assign(url.replace(/\?next=.*$/, ""));
    setState({ kind: "signedOut" });
  }

  const account =
    state.kind === "signedIn" ? (
      <Account email={state.user.email} onSignOut={(all) => void signOut(all)} error={signOutError} />
    ) : null;

  return (
    <main className="mx-auto max-w-5xl px-4 py-12">
      <h1 className="text-2xl font-semibold">Dashboard</h1>
      <div className="mt-6 space-y-6" aria-live="polite">
        {state.kind === "loading" && <p className="text-muted-foreground">Checking your session…</p>}
        {state.kind === "signedOut" && <Alert>You are not signed in.</Alert>}
        {state.kind === "error" && <Alert tone="error">{state.message}</Alert>}
        {state.kind === "signedIn" && (
          // Account is the dashboard's own section (CreatorHome shows it when chosen, and below the message while the
          // creator pages load, fail or do not exist; the legal screen shows it while it holds the dashboard), so
          // sign-out is always reachable and never under other sections.
          <LegalGate account={account}>
            <CreatorHome account={account} />
          </LegalGate>
        )}
      </div>
    </main>
  );
}

/** The signed-in person's account: who is signed in, sign-out (here or everywhere) and the password form. */
function Account({
  email,
  onSignOut,
  error,
}: {
  email: string;
  onSignOut: (everywhere: boolean) => void;
  error: string | null;
}) {
  return (
    <section
      aria-labelledby="account-heading"
      className="space-y-6 rounded-[10px] border border-border/70 p-5 sm:p-6"
    >
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <h2 id="account-heading" className="text-lg font-semibold">
            Account
          </h2>
          <p className="text-sm text-muted-foreground">Signed in as {email}.</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" onClick={() => onSignOut(false)}>
            Sign out
          </Button>
          <Button variant="secondary" onClick={() => onSignOut(true)}>
            Sign out everywhere
          </Button>
        </div>
      </div>
      {error && <Alert tone="error">{error}</Alert>}
      <ChangePassword />
    </section>
  );
}

function ChangePassword() {
  const form = useSubmit(async (data) => {
    const next = text(data, "new");
    if (next !== text(data, "repeat")) return { tone: "error", text: "The new passwords do not match." };
    const result = await browserApi.post("/api/v1/auth/password/change", {
      current_password: text(data, "current"),
      new_password: next,
    });
    return result.ok ? { tone: "info", text: "Your password has been changed." } : failure(result);
  });
  return (
    <section className="max-w-md space-y-4 border-t border-border/60 pt-6" aria-labelledby="change-password">
      <h3 id="change-password" className="font-semibold">
        Change your password
      </h3>
      <form method="post" className="space-y-4" onSubmit={form.onSubmit}>
        <Field
          label="Current password"
          name="current"
          type="password"
          autoComplete="current-password"
          required
        />
        <Field label="New password" name="new" type="password" autoComplete="new-password" required />
        <Field
          label="Repeat the new password"
          name="repeat"
          type="password"
          autoComplete="new-password"
          required
        />
        <SubmitButton pending={form.pending}>Change password</SubmitButton>
      </form>
      <div aria-live="polite">{form.message}</div>
    </section>
  );
}
