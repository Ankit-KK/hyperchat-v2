"use client";

import { Button } from "@hyperchat/ui";
import { useState, type FormEvent } from "react";
import { agency } from "../lib/api";
import { AuthFrame, Field, Submit, message, refusal, text, type Outcome } from "./ui";

/** The API's own words (routers/agency_portal.py), shown for every accepted request: it never says if the address is known. */
export const FORGOT_SENT = "If an agency account exists for this email, a reset link has been sent.";

/**
 * Ask for an owner password reset link (POST /agency/auth/password/forgot, migration 0079). The same answer for every
 * address; the link, valid one hour and once, goes to the account's email. Separate from a HyperChat creator reset.
 */
export function ForgotPassword({ onBack }: { onBack: () => void }) {
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setOutcome(null);
    const result = await agency.forgotPassword(text(new FormData(event.currentTarget), "email"));
    setPending(false);
    // Only a refusal (rate limit, origin, no answer) is shown as itself; success is always the same sentence.
    setOutcome(result.ok ? { tone: "info", text: FORGOT_SENT } : refusal(result));
  }
  return (
    <AuthFrame title="Reset your agency password">
      <form method="post" className="space-y-6" onSubmit={(e) => void submit(e)}>
        <p className="text-sm">
          This resets the partner portal password only. A HyperChat creator account is not changed.
        </p>
        <Field label="Email" name="email" type="email" autoComplete="email" required maxLength={254} />
        <Submit pending={pending}>Send the reset link</Submit>
        <div aria-live="polite">{message(outcome)}</div>
      </form>
      <Button variant="ghost" size="sm" onClick={onBack}>
        Back to sign in
      </Button>
    </AuthFrame>
  );
}
