"use client";

import { Alert } from "@hyperchat/ui";
import { useState } from "react";
import { browserApi } from "../../../lib/browser-api";
import { Field, SubmitButton, failure, text, useSubmit } from "../../../components/forms";

// The backend's own field rules (backend/app/public/signups.py SignupRequest); the API checks them again.
export const EMAIL = "[A-Za-z0-9._%+\\-]+@[A-Za-z0-9.\\-]+\\.[A-Za-z]{2,}";
// ( and ) are escaped: browsers compile `pattern` with the v flag, where a bare one in a class drops the check.
export const MOBILE = "[0-9+\\-\\s\\(\\)]+";

const optional = (form: FormData, name: string) => text(form, name).trim() || null;

/**
 * The creator application (POST /api/v1/public/signups). The signup routes trust only the donor origin tier, which
 * the API answers without credentials, so no cookie is sent. Nothing typed here is put in the address or stored in
 * the browser. The API gives the same answer for a new, repeated or already confirmed email (no enumeration), so the
 * page does too.
 */
export function ApplyForm() {
  const [sent, setSent] = useState(false);
  const form = useSubmit(async (data) => {
    const result = await browserApi.post(
      "/api/v1/public/signups",
      {
        name: text(data, "name").trim(),
        email: text(data, "email").trim(),
        mobile_number: text(data, "mobile_number").trim(),
        youtube_channel: optional(data, "youtube_channel"),
        instagram_handle: optional(data, "instagram_handle"),
      },
      { credentials: "omit" },
    );
    if (result.ok) {
      setSent(true);
      return null;
    }
    if (result.error.kind === "http" && result.error.status === 422)
      return { tone: "error", text: "Some details are not valid. Check each field and try again." };
    if (result.error.kind === "http" && result.error.status === 403)
      return {
        tone: "error",
        text: "Applications cannot be sent from this page right now. Please try again later.",
      };
    return failure(result);
  });

  if (sent)
    return (
      <Alert tone="info">
        Thank you. Check your email for a link to confirm your application; the link works for one hour. An
        application is reviewed only after its email is confirmed. If no email arrives, this address may
        already have an application.
      </Alert>
    );
  return (
    <form method="post" className="space-y-4" onSubmit={form.onSubmit}>
      <Field label="Name" name="name" autoComplete="name" required maxLength={100} />
      <Field
        label="Email"
        name="email"
        type="email"
        autoComplete="email"
        required
        minLength={5}
        maxLength={255}
        pattern={EMAIL}
      />
      <Field
        label="Mobile number"
        name="mobile_number"
        type="tel"
        autoComplete="tel"
        required
        minLength={8}
        maxLength={20}
        pattern={MOBILE}
      />
      <Field label="YouTube channel (optional)" name="youtube_channel" maxLength={500} />
      <Field label="Instagram handle (optional)" name="instagram_handle" maxLength={100} />
      <SubmitButton pending={form.pending}>Send my application</SubmitButton>
      <div aria-live="polite">{form.message}</div>
    </form>
  );
}
