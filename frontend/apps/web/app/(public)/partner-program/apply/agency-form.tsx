"use client";

import { Alert, Label } from "@hyperchat/ui";
import { useId, useRef, useState, type FocusEvent, type FormEvent, type ReactNode } from "react";
import { browserApi } from "../../../../lib/browser-api";
import { SubmitButton, failure, text, useSubmit } from "../../../../components/forms";

// backend/app/agency/applications.py ORG_TYPES, in its order.
const TYPES = [
  ["agency", "Agency"],
  ["esports_organization", "Esports organization"],
  ["talent_manager", "Talent manager"],
  ["creator_network", "Creator network"],
  ["other", "Other"],
] as const;
const EMAIL = /^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$/; // backend public/signups.py EMAIL
const HTTPS = /^https:\/\/\S+$/; // backend agency/applications.py _HTTPS

/** The current Partner Program terms, once a public route publishes them (none does yet: the page passes null). */
export type PartnerTerms = { version: string; sha256: string; url: string };

type Name =
  | "organization_name"
  | "organization_type"
  | "country_code"
  | "website"
  | "social_links"
  | "description"
  | "representative_name"
  | "contact_email";
type Errors = Partial<Record<Name, string>>;

const links = (data: FormData) =>
  text(data, "social_links")
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);

/**
 * The backend's own rules (AgencyApplicationRequest), each as a sentence saying what to change: the website form's
 * approach (hyperchat-frontend src/components/partners/PartnerApplication.tsx at 57a072f119), V2's limits.
 */
export function validate(data: FormData): Errors {
  const v = (name: Name) => text(data, name).trim();
  const errors: Errors = {};
  if (!v("organization_name")) errors.organization_name = "Enter your organization's name.";
  else if (v("organization_name").length > 200) errors.organization_name = "Use 200 characters or fewer.";
  if (!TYPES.some(([value]) => value === v("organization_type")))
    errors.organization_type = "Choose an organization type.";
  if (!/^[A-Za-z]{2}$/.test(v("country_code")))
    errors.country_code = "Enter the country's two-letter code, for example IN.";
  if (v("website") && (!HTTPS.test(v("website")) || v("website").length > 300))
    errors.website = "Enter a full https:// link of at most 300 characters, or leave it empty.";
  const social = links(data);
  if (social.length > 5) errors.social_links = "Enter at most five links.";
  else if (social.some((l) => !HTTPS.test(l) || l.length > 300))
    errors.social_links = "Each link must start with https:// and be at most 300 characters.";
  if (!v("description")) errors.description = "Tell us about your organization.";
  if (!v("representative_name")) errors.representative_name = "Enter your name.";
  if (!EMAIL.test(v("contact_email")) || v("contact_email").length > 254)
    errors.contact_email = "Enter a valid email address.";
  return errors;
}

/**
 * The Partner Program application (POST /api/v1/public/agency-applications; PLAN 3.10 D-B: an app page, the marketing
 * /partner-program stays content). The route trusts only the donor origin tier, so no cookie is sent. It accepts only
 * the current terms' version and text hash: while no terms are published (`terms` null) the form says applications
 * are not open and Send stays disabled, as on the website. Fields are checked as they are left.
 */
export function AgencyApplicationForm({ terms }: { terms: PartnerTerms | null }) {
  const [sent, setSent] = useState(false);
  const [errors, setErrors] = useState<Errors>({});
  const formRef = useRef<HTMLFormElement>(null);
  const id = useId();
  const closedId = `${id}-closed`;
  const form = useSubmit(async (data) => {
    if (!terms) return null;
    const result = await browserApi.post(
      "/api/v1/public/agency-applications",
      {
        organization_name: text(data, "organization_name").trim(),
        organization_type: text(data, "organization_type") as (typeof TYPES)[number][0],
        country_code: text(data, "country_code").trim().toUpperCase(),
        representative_name: text(data, "representative_name").trim(),
        contact_email: text(data, "contact_email").trim(),
        website: text(data, "website").trim() || null,
        social_links: links(data),
        description: text(data, "description").trim(),
        terms_version: terms.version,
        terms_sha256: terms.sha256,
        accept_terms: data.get("accept_terms") === "on",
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

  function submit(event: FormEvent<HTMLFormElement>) {
    const found = validate(new FormData(event.currentTarget));
    setErrors(found);
    const first = Object.keys(found)[0];
    if (first || !terms) {
      event.preventDefault();
      if (first) formRef.current?.querySelector<HTMLElement>(`[name="${first}"]`)?.focus();
      return;
    }
    void form.onSubmit(event);
  }
  /** As a field is left, its own message is set or cleared; the others stay as they are. */
  function left(event: FocusEvent<HTMLFormElement>) {
    const target: EventTarget = event.target;
    if (
      !(target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) ||
      !target.name ||
      !formRef.current
    )
      return;
    const name = target.name as Name;
    const found = validate(new FormData(formRef.current))[name];
    setErrors((all) => {
      const next = { ...all };
      if (found && target.value.trim() !== "") next[name] = found;
      else if (!found) delete next[name];
      return next;
    });
  }

  if (sent)
    return (
      <Alert tone="info">
        Thank you. Your application was received and HyperChat will review it. An approval on its own pays
        nothing and sets no commission rate.
      </Alert>
    );
  const field = (
    name: Name,
    label: string,
    control: (a: Record<string, unknown>) => ReactNode,
    wide = false,
  ) => {
    const fid = `${id}-${name}`;
    const err = errors[name];
    return (
      <div className={wide ? "hc-partner-wide space-y-1" : "space-y-1"}>
        <Label htmlFor={fid}>{label}</Label>
        {control({
          id: fid,
          name,
          "aria-invalid": err ? true : undefined,
          "aria-describedby": err ? `${fid}-error` : undefined,
        })}
        {err && (
          <p id={`${fid}-error`} className="hc-partner-error">
            {err}
          </p>
        )}
      </div>
    );
  };
  // Layout from the website's partner application (PartnerApplication.tsx and PartnerProgramPage.css at 57a072f119).
  return (
    <form method="post" noValidate className="hc-partner-form" ref={formRef} onSubmit={submit} onBlur={left}>
      <div className="hc-partner-notice" id={closedId}>
        <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" focusable="false">
          <rect
            x="4"
            y="11"
            width="16"
            height="10"
            rx="2"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
          />
          <path d="M8 11V7a4 4 0 0 1 8 0v4" fill="none" stroke="currentColor" strokeWidth="2" />
        </svg>
        {terms ? (
          <p>Applications are reviewed by HyperChat. An approval on its own pays nothing.</p>
        ) : (
          <p>
            <strong>Partner applications are not open yet.</strong> They open once HyperChat publishes the
            Partner Program terms. You can check your details here; nothing is sent.
          </p>
        )}
      </div>
      <fieldset>
        <legend>Your organization</legend>
        <div className="hc-partner-fields">
          {field("organization_name", "Organization name", (a) => (
            <input {...a} autoComplete="organization" maxLength={200} />
          ))}
          {field("organization_type", "Organization type", (a) => (
            <select {...a} defaultValue="agency">
              {TYPES.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          ))}
          {field("country_code", "Country (2-letter code, e.g. IN)", (a) => (
            <input {...a} autoComplete="country" maxLength={2} />
          ))}
          {field("website", "Website (optional, https://)", (a) => (
            <input {...a} type="url" autoComplete="url" maxLength={300} />
          ))}
          {field(
            "social_links",
            "Social links (optional, up to 5, one https:// link per line)",
            (a) => (
              <textarea {...a} rows={3} />
            ),
            true,
          )}
          {field(
            "description",
            "About your organization",
            (a) => (
              <textarea {...a} maxLength={2000} rows={4} />
            ),
            true,
          )}
        </div>
      </fieldset>
      <hr className="hc-partner-rule" />
      <fieldset>
        <legend>Your point of contact</legend>
        <div className="hc-partner-fields">
          {field("representative_name", "Your name", (a) => (
            <input {...a} autoComplete="name" maxLength={200} />
          ))}
          {field("contact_email", "Contact email", (a) => (
            <input {...a} type="email" autoComplete="email" maxLength={254} />
          ))}
        </div>
      </fieldset>
      {terms && (
        <label className="hc-partner-terms">
          <input type="checkbox" name="accept_terms" />
          <span>
            I accept the{" "}
            <a className="underline" href={terms.url}>
              Partner Program terms
            </a>{" "}
            (version {terms.version}).
          </span>
        </label>
      )}
      {terms ? (
        <SubmitButton pending={form.pending}>Send the application</SubmitButton>
      ) : (
        <button type="submit" disabled aria-describedby={closedId} className="hc-partner-closed">
          Send the application
        </button>
      )}
      <div aria-live="polite" className="mt-6">
        {form.message}
      </div>
    </form>
  );
}
