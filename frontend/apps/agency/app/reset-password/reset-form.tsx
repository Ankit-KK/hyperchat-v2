"use client";

import { Alert } from "@hyperchat/ui";
import Link from "next/link";
import { useState, type FormEvent } from "react";
import { agency } from "../../lib/api";
import { AuthFrame, Field, Submit, message, refusal, type Outcome } from "../ui";

/**
 * Set a new owner password with the emailed link (POST /agency/auth/password/reset). The link works once; afterwards
 * every agency session of the account is signed out, so the owner signs in again. The token leaves the address bar
 * once spent, and is never stored.
 */
export function ResetPassword({ token }: { token?: string }) {
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);
  const [done, setDone] = useState(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending || !token) return;
    const form = new FormData(event.currentTarget);
    const password = String(form.get("password") ?? "");
    if (password !== String(form.get("repeat") ?? ""))
      return setOutcome({ tone: "error", text: "The passwords do not match." });
    setPending(true);
    setOutcome(null);
    const result = await agency.resetPassword(token, password);
    setPending(false);
    if (!result.ok) return setOutcome(refusal(result));
    window.history.replaceState(null, "", "/reset-password"); // the spent link leaves the address and its history entry
    setDone(true);
  }
  if (!token)
    return (
      <AuthFrame title="Reset your agency password">
        <Alert tone="error">This link is incomplete. Open the link from your email again.</Alert>
      </AuthFrame>
    );
  return (
    <AuthFrame title="Reset your agency password">
      {done ? (
        <div className="space-y-4">
          <Alert>Your password is changed, and every session of this account is signed out.</Alert>
          <Link href="/" className="underline">
            Sign in to the partner portal
          </Link>
        </div>
      ) : (
        <form method="post" className="space-y-6" onSubmit={(e) => void submit(e)}>
          <Field
            label="New password"
            name="password"
            type="password"
            autoComplete="new-password"
            required
            maxLength={1024}
          />
          <Field
            label="Repeat the new password"
            name="repeat"
            type="password"
            autoComplete="new-password"
            required
            maxLength={1024}
          />
          <Submit pending={pending}>Set the new password</Submit>
          <div aria-live="polite">{message(outcome)}</div>
        </form>
      )}
    </AuthFrame>
  );
}
