"use client";

import { Alert, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import { browserApi } from "../../../../lib/browser-api";
import { Field, SubmitButton, failure, text, useSubmit } from "../../../../components/forms";
import { EMAIL } from "../../apply/apply-form";

// backend/app/agency/applications.py ORG_TYPES, in its order.
const TYPES = [
  ["agency", "Agency"],
  ["esports_organization", "Esports organization"],
  ["talent_manager", "Talent manager"],
  ["creator_network", "Creator network"],
  ["other", "Other"],
] as const;
const HTTPS = "https://\\S+";

/**
 * The Partner Program application (POST /api/v1/public/agency-applications; PLAN 3.10 D-B: an app page, the marketing
 * /partner-program stays content). The route trusts only the donor origin tier, so no cookie is sent. It needs the
 * current terms' version and text hash, which no public route publishes yet: the form sends them empty, so the API
 * answers with its own sentence (closed, or "accept the current terms") until that route and the approved text exist.
 */
export function AgencyApplicationForm() {
  const [sent, setSent] = useState(false);
  const typeId = useId();
  const linksId = useId();
  const aboutId = useId();
  const form = useSubmit(async (data) => {
    const result = await browserApi.post(
      "/api/v1/public/agency-applications",
      {
        organization_name: text(data, "organization_name").trim(),
        organization_type: text(data, "organization_type") as (typeof TYPES)[number][0],
        country_code: text(data, "country_code").trim().toUpperCase(),
        representative_name: text(data, "representative_name").trim(),
        contact_email: text(data, "contact_email").trim(),
        website: text(data, "website").trim() || null,
        social_links: text(data, "social_links")
          .split("\n")
          .map((l) => l.trim())
          .filter(Boolean),
        description: text(data, "description").trim(),
        terms_version: "",
        terms_sha256: "",
        accept_terms: false,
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
        Thank you. Your application was received and HyperChat will review it. An approval on its own pays
        nothing and sets no commission rate.
      </Alert>
    );
  return (
    <form method="post" className="space-y-4" onSubmit={form.onSubmit}>
      <Field label="Organization name" name="organization_name" required maxLength={200} />
      <div className="space-y-1">
        <Label htmlFor={typeId}>Organization type</Label>
        <select id={typeId} name="organization_type" required className="h-10 w-full rounded-md border px-2">
          {TYPES.map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
      </div>
      <Field
        label="Country (2-letter code, e.g. IN)"
        name="country_code"
        required
        minLength={2}
        maxLength={2}
        pattern="[A-Za-z]{2}"
      />
      <Field label="Your name" name="representative_name" autoComplete="name" required maxLength={200} />
      <Field
        label="Contact email"
        name="contact_email"
        type="email"
        autoComplete="email"
        required
        minLength={5}
        maxLength={254}
        pattern={EMAIL}
      />
      <Field label="Website (optional, https://)" name="website" type="url" maxLength={300} pattern={HTTPS} />
      <div className="space-y-1">
        <Label htmlFor={linksId}>Social links (optional, up to 5, one https:// link per line)</Label>
        <textarea id={linksId} name="social_links" rows={3} className="w-full rounded-md border p-2" />
      </div>
      <div className="space-y-1">
        <Label htmlFor={aboutId}>About your organization</Label>
        <textarea
          id={aboutId}
          name="description"
          required
          maxLength={2000}
          rows={5}
          className="w-full rounded-md border p-2"
        />
      </div>
      <p className="text-sm">
        The Partner Program terms are not published yet, so there is nothing to accept here and HyperChat
        answers below whether applications are open.
      </p>
      <SubmitButton pending={form.pending}>Send the application</SubmitButton>
      <div aria-live="polite">{form.message}</div>
    </form>
  );
}
