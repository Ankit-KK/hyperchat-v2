"use client";

import { Alert, buttonVariants } from "@hyperchat/ui";
import Link from "next/link";
import { useState } from "react";
import { API_BASE_URL } from "../../../lib/api";
import { browserApi } from "../../../lib/browser-api";
import { safeNext } from "../../../lib/hosts";
import {
  AuthCard,
  Field,
  SubmitButton,
  failure,
  goToDashboard,
  text,
  useSubmit,
} from "../../../components/forms";

/**
 * Why a Google sign-in came back to `/?error=` (backend routers/auth.py google_callback). Only these fixed sentences
 * are ever shown: the query value itself is never rendered.
 */
const GOOGLE_ERRORS: Record<string, string> = {
  google_cancelled: "Google sign-in was cancelled.",
  no_account: "No HyperChat account uses this Google address.",
  account_disabled: "This account is disabled.",
  email_verification_sent:
    "Check your email: we sent you a link to confirm your address. Open it, then sign in again.",
  admin_google_not_linked: "Administrators sign in with their password and passkey on the admin site.",
};
const GOOGLE_FAILED = "Google sign-in failed. Please try again.";

export function googleErrorText(code: string | undefined): string | null {
  return code ? (GOOGLE_ERRORS[code] ?? GOOGLE_FAILED) : null;
}

export function SignIn({ error, next }: { error?: string; next?: string }) {
  const target = safeNext(next);
  const [unverified, setUnverified] = useState<string | null>(null);
  const google = `${API_BASE_URL}/api/v1/auth/google/start?redirect=${encodeURIComponent(target)}`;

  const signIn = useSubmit(async (form) => {
    const email = text(form, "email");
    const result = await browserApi.login(email, text(form, "password"));
    if (!result.ok) {
      // 403 email_verification_sent: the API has just sent a confirmation link; offer another one.
      setUnverified(
        result.error.kind === "http" && result.error.code === "email_verification_sent" ? email : null,
      );
      return failure(result);
    }
    if (result.data.user.role === "admin") {
      // The API has already set an admin session here; end it so none outlives the refusal.
      const out = await browserApi.logout();
      if (out.ok || out.error.kind === "unauthorized")
        return { tone: "info", text: "Administrators sign in on the admin site." };
      return {
        tone: "error",
        text: (
          <>
            Administrators sign in on the admin site. Sign-out did not complete: {failure(out)?.text} Close
            this browser window.
          </>
        ),
      };
    }
    if (goToDashboard(target)) return { tone: "info", text: "Signed in. Opening your dashboard…" };
    return { tone: "info", text: "Signed in." };
  });

  const resend = useSubmit(async () => {
    const result = await browserApi.post("/api/v1/auth/email/resend", { email: unverified ?? "" });
    return result.ok
      ? { tone: "info", text: "If this email needs confirming, a new link has been sent." }
      : failure(result);
  });

  const googleError = googleErrorText(error);
  return (
    <AuthCard title="Sign in to HyperChat">
      {googleError && <Alert tone="error">{googleError}</Alert>}
      <form method="post" className="space-y-4" onSubmit={signIn.onSubmit}>
        <Field label="Email" name="email" type="email" autoComplete="email" required />
        <Field label="Password" name="password" type="password" autoComplete="current-password" required />
        <SubmitButton pending={signIn.pending}>Sign in</SubmitButton>
      </form>
      <div aria-live="polite">{signIn.message}</div>
      {unverified && (
        <form method="post" onSubmit={resend.onSubmit} className="space-y-2">
          <SubmitButton pending={resend.pending}>Send a new confirmation link</SubmitButton>
          <div aria-live="polite">{resend.message}</div>
        </form>
      )}
      <a className={buttonVariants({ variant: "secondary", className: "w-full" })} href={google}>
        Sign in with Google
      </a>
      <p className="text-sm">
        <Link className="underline" href="/forgot-password">
          Forgot your password?
        </Link>
      </p>
    </AuthCard>
  );
}
