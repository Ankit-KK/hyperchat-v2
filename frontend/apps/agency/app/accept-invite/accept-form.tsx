"use client";

import { Alert } from "@hyperchat/ui";
import { useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";
import { agency } from "../../lib/api";
import { Field, Submit, message, refusal, type Outcome } from "../ui";

/**
 * Accept the agency owner invitation (POST /agency/auth/invites/accept): creates the owner account, a separate
 * identity from any HyperChat creator account, and signs it in; then the portal opens without the token in the address.
 */
export function AcceptInvite({ token }: { token?: string }) {
  const router = useRouter();
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending || !token) return;
    const form = new FormData(event.currentTarget);
    const password = String(form.get("password") ?? "");
    if (password !== String(form.get("repeat") ?? ""))
      return setOutcome({ tone: "error", text: "The passwords do not match." });
    setPending(true);
    setOutcome(null);
    const result = await agency.acceptInvite(token, password);
    setPending(false);
    if (result.ok)
      router.replace("/"); // replace: the token leaves the history entry too
    else setOutcome(refusal(result));
  }
  return (
    <main className="mx-auto max-w-md space-y-4 px-4 py-16">
      <h1 className="text-2xl font-semibold">Create your agency account</h1>
      {token ? (
        <form method="post" className="space-y-4" onSubmit={(e) => void submit(e)}>
          <p className="text-sm">
            This account is only for your agency&apos;s partner portal. It is separate from any HyperChat
            creator account.
          </p>
          <Field
            label="Password"
            name="password"
            type="password"
            autoComplete="new-password"
            required
            maxLength={1024}
          />
          <Field
            label="Repeat the password"
            name="repeat"
            type="password"
            autoComplete="new-password"
            required
            maxLength={1024}
          />
          <Submit pending={pending}>Create the account</Submit>
          <div aria-live="polite">{message(outcome)}</div>
        </form>
      ) : (
        <Alert tone="error">This link is incomplete. Open the link from your email again.</Alert>
      )}
    </main>
  );
}
