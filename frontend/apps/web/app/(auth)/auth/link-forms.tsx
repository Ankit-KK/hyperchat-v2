"use client";

import { Alert } from "@hyperchat/ui";
import Link from "next/link";
import { useState } from "react";
import { browserApi } from "../../../lib/browser-api";
import {
  AuthCard,
  Field,
  SubmitButton,
  failure,
  goToDashboard,
  text,
  useSubmit,
  type Outcome,
} from "../../../components/forms";

const SIGN_IN = (
  <Link className="underline" href="/">
    Sign in
  </Link>
);
const MISSING_LINK = "This link is incomplete. Open the link from your email again.";

/** Two password fields that must match; the API enforces every other rule and its message is shown. */
function NewPassword({ label = "New password" }: { label?: string }) {
  return (
    <>
      <Field label={label} name="password" type="password" autoComplete="new-password" required />
      <Field label="Repeat the password" name="repeat" type="password" autoComplete="new-password" required />
    </>
  );
}
const mismatch = (form: FormData): Outcome =>
  text(form, "password") === text(form, "repeat")
    ? null
    : { tone: "error", text: "The passwords do not match." };

export function ForgotPassword() {
  const form = useSubmit(async (data) => {
    const result = await browserApi.post("/api/v1/auth/password/forgot", { email: text(data, "email") });
    return result.ok
      ? { tone: "info", text: "If an account exists for this email, a reset link has been sent." }
      : failure(result);
  });
  return (
    <AuthCard title="Reset your password">
      <form method="post" className="space-y-4" onSubmit={form.onSubmit}>
        <Field label="Email" name="email" type="email" autoComplete="email" required />
        <SubmitButton pending={form.pending}>Send a reset link</SubmitButton>
      </form>
      <div aria-live="polite">{form.message}</div>
      <p className="text-sm">{SIGN_IN}</p>
    </AuthCard>
  );
}

export function ResetPassword({ token }: { token?: string }) {
  const [done, setDone] = useState(false);
  const form = useSubmit(async (data) => {
    const wrong = mismatch(data);
    if (wrong) return wrong;
    const result = await browserApi.post("/api/v1/auth/password/reset", {
      token: token ?? "",
      new_password: text(data, "password"),
    });
    if (!result.ok) return failure(result);
    setDone(true);
    return {
      tone: "info",
      text: "Your password has been reset. You can now sign in with your new password.",
    };
  });
  if (!token) return <Missing title="Choose a new password" />;
  return (
    <AuthCard title="Choose a new password">
      {!done && (
        <form method="post" className="space-y-4" onSubmit={form.onSubmit}>
          <NewPassword />
          <SubmitButton pending={form.pending}>Save the new password</SubmitButton>
        </form>
      )}
      <div aria-live="polite">{form.message}</div>
      <p className="text-sm">{SIGN_IN}</p>
    </AuthCard>
  );
}

/**
 * Email links are redeemed by a click, never on page load: mail scanners open links, and a single-use token spent by
 * a scanner would leave the person with a dead link.
 */
export function VerifyEmail({ token }: { token?: string }) {
  const [failed, setFailed] = useState(false);
  const confirm = useSubmit(async () => {
    const result = await browserApi.post("/api/v1/auth/email/verify", { token: token ?? "" });
    setFailed(!result.ok);
    return result.ok ? { tone: "info", text: <>Your email is confirmed. {SIGN_IN}.</> } : failure(result);
  });
  const resend = useSubmit(async (data) => {
    const result = await browserApi.post("/api/v1/auth/email/resend", { email: text(data, "email") });
    return result.ok
      ? { tone: "info", text: "If this email needs confirming, a new link has been sent." }
      : failure(result);
  });
  if (!token) return <Missing title="Confirm your email" />;
  return (
    <AuthCard title="Confirm your email">
      <form method="post" onSubmit={confirm.onSubmit}>
        <SubmitButton pending={confirm.pending}>Confirm my email</SubmitButton>
      </form>
      <div aria-live="polite">{confirm.message}</div>
      {failed && (
        <form method="post" className="space-y-4" onSubmit={resend.onSubmit}>
          <Field label="Email" name="email" type="email" autoComplete="email" required />
          <SubmitButton pending={resend.pending}>Send a new link</SubmitButton>
          <div aria-live="polite">{resend.message}</div>
        </form>
      )}
    </AuthCard>
  );
}

/** Creates the account from an invitation (the only way an account is made) and signs it in. */
export function AcceptInvite({ token }: { token?: string }) {
  const form = useSubmit(async (data) => {
    const wrong = mismatch(data);
    if (wrong) return wrong;
    const result = await browserApi.acceptInvite(
      token ?? "",
      text(data, "password"),
      text(data, "username").trim(),
    );
    if (!result.ok) return failure(result);
    if (goToDashboard("/")) return { tone: "info", text: "Your account is ready. Opening your dashboard…" };
    return { tone: "info", text: "Your account is ready." };
  });
  if (!token) return <Missing title="Accept your invitation" />;
  return (
    <AuthCard title="Accept your invitation">
      <form method="post" className="space-y-4" onSubmit={form.onSubmit}>
        <Field label="Username (optional)" name="username" autoComplete="username" maxLength={50} />
        <NewPassword label="Password" />
        <SubmitButton pending={form.pending}>Create my account</SubmitButton>
      </form>
      <div aria-live="polite">{form.message}</div>
    </AuthCard>
  );
}

/**
 * Confirms a creator application's email. The signup routes trust only the donor origin tier, which the API answers
 * without credentials, so these calls send no cookie.
 */
export function ConfirmApplication({ token }: { token?: string }) {
  const [failed, setFailed] = useState(false);
  const confirm = useSubmit(async () => {
    const result = await browserApi.post(
      "/api/v1/public/signups/confirm",
      { token: token ?? "" },
      { credentials: "omit" },
    );
    setFailed(!result.ok);
    return result.ok
      ? { tone: "info", text: "Your application is confirmed. We will email you once it has been reviewed." }
      : failure(result);
  });
  const resend = useSubmit(async (data) => {
    const result = await browserApi.post(
      "/api/v1/public/signups/resend",
      { email: text(data, "email") },
      { credentials: "omit" },
    );
    return result.ok
      ? { tone: "info", text: "If this application needs confirming, a new link has been sent." }
      : failure(result);
  });
  if (!token) return <Missing title="Confirm your application" />;
  return (
    <AuthCard title="Confirm your application">
      <form method="post" onSubmit={confirm.onSubmit}>
        <SubmitButton pending={confirm.pending}>Confirm my application</SubmitButton>
      </form>
      <div aria-live="polite">{confirm.message}</div>
      {failed && (
        <form method="post" className="space-y-4" onSubmit={resend.onSubmit}>
          <Field label="Email" name="email" type="email" autoComplete="email" required />
          <SubmitButton pending={resend.pending}>Send a new link</SubmitButton>
          <div aria-live="polite">{resend.message}</div>
        </form>
      )}
    </AuthCard>
  );
}

const day = (iso: string) =>
  new Date(iso).toLocaleDateString("en-IN", {
    day: "numeric",
    month: "long",
    year: "numeric",
    timeZone: "Asia/Kolkata",
  });

/** Shows the status of the one Partner Program application the emailed link names. Sends no cookie, as above. */
export function PartnerApplicationStatus({ token }: { token?: string }) {
  const form = useSubmit(async () => {
    const result = await browserApi.post(
      "/api/v1/public/agency-applications/status",
      { token: token ?? "" },
      { credentials: "omit" },
    );
    if (!result.ok) return failure(result);
    const { message, applied_at, decided_at } = result.data;
    return {
      tone: "info",
      text: `${message} Applied on ${day(applied_at)}${decided_at ? `, decided on ${day(decided_at)}` : ""}.`,
    };
  });
  if (!token) return <Missing title="Your Partner Program application" />;
  return (
    <AuthCard title="Your Partner Program application">
      <form method="post" onSubmit={form.onSubmit}>
        <SubmitButton pending={form.pending}>Show the status</SubmitButton>
      </form>
      <div aria-live="polite">{form.message}</div>
    </AuthCard>
  );
}

function Missing({ title }: { title: string }) {
  return (
    <AuthCard title={title}>
      <Alert tone="error">{MISSING_LINK}</Alert>
    </AuthCard>
  );
}
