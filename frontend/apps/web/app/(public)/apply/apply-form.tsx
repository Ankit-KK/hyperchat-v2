"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useId, useState } from "react";
import { useAgencyInvite, type Invite } from "../../../lib/agency-invite";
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
 *
 * Opened from an agency link (lib/agency-invite.ts), the form names the inviting agency and sends the invitation only
 * with the creator agreement the applicant accepted. A link that cannot be used is said so; the form then sends a
 * plain application only after the applicant chooses that.
 */
export function ApplyForm({ agreements }: { agreements?: Readonly<Record<string, string>> } = {}) {
  /** False, or sent: with the inviting agency's name for an application through its link. */
  const [sent, setSent] = useState<false | { agency: string | null }>(false);
  const hintId = useId();
  const agency = useAgencyInvite(agreements);
  const { invite } = agency;
  const form = useSubmit(async (data) => {
    const viaAgency = invite?.kind === "ready";
    if (viaAgency && agency.rechecking)
      return {
        tone: "info",
        text: "The creator agreement is being checked again. Read it once it is shown.",
      };
    const fields = agency.fields(data.get("accept_agreement") === "yes");
    if (viaAgency && !fields)
      return { tone: "error", text: "Accept the creator agreement to apply through this invitation." };
    const result = await browserApi.post(
      "/api/v1/public/signups",
      {
        name: text(data, "name").trim(),
        email: text(data, "email").trim(),
        mobile_number: text(data, "mobile_number").trim(),
        youtube_channel: optional(data, "youtube_channel"),
        instagram_handle: optional(data, "instagram_handle"),
        ...fields,
      },
      { credentials: "omit" },
    );
    if (result.ok) {
      setSent({ agency: fields && invite?.kind === "ready" ? invite.agency : null });
      return null;
    }
    if (viaAgency && result.error.kind === "http" && result.error.status === 503) {
      agency.unavailable();
      return null;
    }
    if (viaAgency && result.error.kind === "http" && result.error.code === "agreement_not_accepted") {
      void agency.check(); // the configured agreement changed since the page read it
      return { tone: "error", text: "The creator agreement has changed. Read it again before you apply." };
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
        {sent.agency && (
          <>
            {" "}
            The email names {sent.agency} when the application is linked to the agency. If it does not name{" "}
            {sent.agency}, the application is not linked to the agency.
          </>
        )}
      </Alert>
    );
  if (invite && invite.kind !== "ready")
    return (
      <InviteProblem invite={invite} onRetry={() => void agency.check()} onWithout={agency.applyWithout} />
    );
  return (
    <form method="post" className="space-y-4" onSubmit={form.onSubmit}>
      {invite && <Alert tone="info">{invite.agency} invited you to apply to HyperChat.</Alert>}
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
        aria-describedby={invite ? hintId : undefined}
      />
      {invite && (
        // 0078 records the link only for the invited address; the API answers the same either way (no enumeration)
        <p id={hintId} className="text-sm">
          Use the email address the agency invited. The invitation works only with that address.
        </p>
      )}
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
      {invite && (
        <Agreement
          key={agency.round}
          version={invite.version}
          text={invite.text}
          checking={agency.rechecking}
        />
      )}
      <SubmitButton pending={form.pending}>Send my application</SubmitButton>
      <div aria-live="polite">{form.message}</div>
      {invite && (
        <Button type="button" variant="ghost" onClick={agency.applyWithout}>
          Apply without {invite.agency}
        </Button>
      )}
    </form>
  );
}

/** The agreement exactly as hashed (lib/agency-agreements.ts), and its acceptance. */
function Agreement({ version, text: body, checking }: { version: string; text: string; checking: boolean }) {
  const id = useId();
  return (
    <div className="space-y-2">
      <h2 id={id} className="text-sm font-semibold">
        Creator agreement (version {version})
      </h2>
      <div
        role="region"
        aria-labelledby={id}
        className="whitespace-pre-wrap rounded-md border border-border p-3 text-sm"
      >
        {body}
      </div>
      <label className="flex items-start gap-2 text-sm">
        <input
          type="checkbox"
          name="accept_agreement"
          value="yes"
          required
          disabled={checking}
          className="mt-1"
        />
        <span>I have read and accept the creator agreement (version {version}).</span>
      </label>
      {checking && <p className="text-sm">Checking the creator agreement again…</p>}
    </div>
  );
}

const PROBLEM: Record<Exclude<Invite["kind"], "ready" | "refused">, string> = {
  checking: "Checking your agency invitation…",
  invalid:
    "This agency invitation link is invalid or has expired. Ask the agency for a new link, or apply without it.",
  unavailable:
    "Applications through an agency invitation are not available right now. Please try again later, or apply without it.",
};

/** An agency link that cannot be used yet: said so, never dropped; applying without it is the applicant's choice. */
function InviteProblem({
  invite,
  onRetry,
  onWithout,
}: {
  invite: Exclude<Invite, { kind: "ready" }>;
  onRetry: () => void;
  onWithout: () => void;
}) {
  if (invite.kind === "checking") return <p className="text-sm">{PROBLEM.checking}</p>;
  return (
    <div className="space-y-4">
      <Alert tone="error">{invite.kind === "refused" ? invite.message : PROBLEM[invite.kind]}</Alert>
      <div className="flex flex-wrap gap-2">
        {invite.kind !== "invalid" && (
          <Button type="button" variant="secondary" onClick={onRetry}>
            Try again
          </Button>
        )}
        <Button type="button" variant="secondary" onClick={onWithout}>
          Apply without the agency
        </Button>
      </div>
    </div>
  );
}
