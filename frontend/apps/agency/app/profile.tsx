"use client";

import { Button, Input, Label } from "@hyperchat/ui";
import { useId, useState, type FormEvent } from "react";
import { agency, type Profile as ProfileData, type ProfilePatch } from "../lib/api";
import { day, message, refusal, text, useRead, type Outcome } from "./ui";

/**
 * The agency's own profile, contact and logo (0119, 11.14), private: HyperChat's administrators see it, nobody else.
 * The organisation's name and country are read only (creators agreed to a named agency), and the contact address never
 * changes the sign-in address.
 */
const LOGO_TYPES = ["image/jpeg", "image/png", "image/webp"];
const LOGO_MAX = 5 * 1024 * 1024;
const UNCLEAR: Outcome = {
  tone: "error",
  text: "No clear answer from HyperChat. Reload the page to see what was saved before you try again.",
};
const answer = (r: Parameters<typeof refusal>[0]) =>
  !r.ok && (r.error.kind === "http" || r.error.kind === "unauthorized") ? refusal(r) : UNCLEAR;

export function logoProblem(file: File): string | null {
  if (!LOGO_TYPES.includes(file.type)) return "Choose a JPG, PNG or WebP picture.";
  if (file.size === 0) return "The picture is empty.";
  if (file.size > LOGO_MAX) return "The picture is too large. The limit is 5 MB.";
  return null;
}

/** Only what differs from the stored profile, so a save never puts back a field changed elsewhere meanwhile. */
export function profilePatch(stored: ProfileData, form: FormData): ProfilePatch {
  const patch: ProfilePatch = {};
  const website = text(form, "website") || null;
  const links = text(form, "social_links").split(/\s+/).filter(Boolean);
  const description = text(form, "description").replaceAll("\r\n", "\n");
  const contact = {
    name: text(form, "contact_name"),
    email: text(form, "contact_email").toLowerCase(),
    phone: text(form, "contact_phone") || null,
  };
  const { name, email, phone } = stored.contact;
  if (website !== stored.website) patch.website = website;
  if (links.join(" ") !== stored.social_links.join(" ")) patch.social_links = links;
  if (description !== stored.description.replaceAll("\r\n", "\n")) patch.description = description;
  if (contact.name !== name || contact.email !== email || contact.phone !== phone) patch.contact = contact;
  return patch;
}

function patchProblem(patch: ProfilePatch): string | null {
  const links = patch.social_links ?? [];
  if (links.length > 5) return "Enter at most 5 social links.";
  if ([...links, patch.website ?? "https://x"].some((l) => !/^https:\/\/\S+$/.test(l) || l.length > 300))
    return "Each link must start with https:// and have at most 300 characters.";
  return null;
}

export function Profile({ signedOut }: { signedOut: () => void }) {
  const { data, failed, reload } = useRead(agency.profile, signedOut);
  const [saved, setSaved] = useState<ProfileData | null>(null); // the profile a write answered: newer than the read
  const profile = saved ?? data?.profile;
  return (
    <section aria-labelledby="profile-heading" className="space-y-6">
      <h2 id="profile-heading" className="text-lg font-semibold">
        Agency profile
      </h2>
      {message(failed)}
      {failed && (
        <Button size="sm" variant="secondary" onClick={reload}>
          Try again
        </Button>
      )}
      {profile && (
        <>
          <p className="text-sm">
            {profile.organization.name} · {profile.organization.country_code} · last changed{" "}
            {day(profile.updated_at)}
          </p>
          <p className="text-sm text-muted-foreground">
            Only you and HyperChat see this profile. To change the agency&apos;s name or country, contact
            HyperChat support.
          </p>
          <Logo profile={profile} onSaved={setSaved} signedOut={signedOut} />
          <Details profile={profile} onSaved={setSaved} signedOut={signedOut} />
        </>
      )}
    </section>
  );
}

type Part = { profile: ProfileData; onSaved: (profile: ProfileData) => void; signedOut: () => void };

function Logo({ profile, onSaved, signedOut }: Part) {
  const id = useId();
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);

  async function upload(file: File | undefined, field: HTMLInputElement) {
    if (!file || pending) return;
    const bad = logoProblem(file);
    if (bad) {
      field.value = "";
      return setOutcome({ tone: "error", text: bad });
    }
    setPending(true);
    setOutcome(null);
    const r = await agency.uploadLogo(file);
    setPending(false);
    field.value = "";
    if (!r.ok) return r.error.kind === "unauthorized" ? signedOut() : setOutcome(answer(r));
    setOutcome({ tone: "info", text: "Logo saved." });
    onSaved(r.data.profile);
  }

  return (
    <div className="space-y-2">
      <h3 className="font-semibold">Logo</h3>
      <p className="text-sm">
        {profile.logo ? `Uploaded, ${profile.logo.width} × ${profile.logo.height} pixels.` : "No logo yet."}
      </p>
      {profile.logo && (
        // the key: a replaced logo is read again
        <LogoPicture key={profile.updated_at} name={profile.organization.name} signedOut={signedOut} />
      )}
      <Label htmlFor={id}>{profile.logo ? "Replace the logo" : "Upload a logo"}</Label>
      <input
        id={id}
        type="file"
        accept={LOGO_TYPES.join(",")}
        disabled={pending}
        onChange={(e) => void upload(e.target.files?.[0], e.currentTarget)}
        className="block text-sm"
      />
      <p className="text-xs text-muted-foreground">JPG, PNG or WebP, up to 5 MB.</p>
      {pending && <p role="status">Uploading…</p>}
      <div aria-live="polite">{message(outcome)}</div>
    </div>
  );
}

function LogoPicture({ name, signedOut }: { name: string; signedOut: () => void }) {
  const { data, failed, reload } = useRead(agency.logo, signedOut);
  if (data)
    // eslint-disable-next-line @next/next/no-img-element -- a data: URL read with the session: nothing to optimise
    return <img src={data} alt={`Logo of ${name}`} className="max-h-40 max-w-full rounded-md border" />;
  if (!failed) return <p className="text-sm text-muted-foreground">Loading the logo…</p>;
  return (
    <>
      <p role="alert" className="text-sm">
        The logo could not be shown.
      </p>
      <Button size="sm" variant="secondary" onClick={reload}>
        Show the logo again
      </Button>
    </>
  );
}

const AREA = "w-full rounded-md border border-border bg-background p-2 text-sm";

function Details({ profile, onSaved, signedOut }: Part) {
  const id = useId();
  const [base, setBase] = useState(profile); // what the fields started from; a logo upload must not change it
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const patch = profilePatch(base, new FormData(event.currentTarget));
    if (Object.keys(patch).length === 0) return setOutcome({ tone: "info", text: "Nothing to save." });
    const bad = patchProblem(patch);
    if (bad) return setOutcome({ tone: "error", text: bad });
    setPending(true);
    setOutcome(null);
    const r = await agency.saveProfile(patch);
    setPending(false);
    if (!r.ok) return r.error.kind === "unauthorized" ? signedOut() : setOutcome(answer(r));
    setOutcome({ tone: "info", text: "Saved." });
    setBase(r.data.profile);
    onSaved(r.data.profile);
  }

  return (
    <form method="post" className="space-y-4" onSubmit={(e) => void save(e)}>
      <h3 className="font-semibold">Details and contact</h3>
      <div className="space-y-1">
        <Label htmlFor={`${id}-w`}>Website (optional)</Label>
        <Input
          id={`${id}-w`}
          name="website"
          inputMode="url"
          maxLength={300}
          defaultValue={profile.website ?? ""}
        />
      </div>
      <div className="space-y-1">
        <Label htmlFor={`${id}-s`}>Social links (optional, one per line, up to 5)</Label>
        <textarea
          id={`${id}-s`}
          name="social_links"
          rows={3}
          className={AREA}
          defaultValue={profile.social_links.join("\n")}
        />
      </div>
      <div className="space-y-1">
        <Label htmlFor={`${id}-d`}>Description</Label>
        <textarea
          id={`${id}-d`}
          name="description"
          rows={4}
          maxLength={2000}
          required
          className={AREA}
          defaultValue={profile.description}
        />
      </div>
      <div className="space-y-1">
        <Label htmlFor={`${id}-n`}>Contact name</Label>
        <Input
          id={`${id}-n`}
          name="contact_name"
          required
          maxLength={200}
          defaultValue={profile.contact.name}
        />
      </div>
      <div className="space-y-1">
        <Label htmlFor={`${id}-e`}>Contact email</Label>
        <Input
          id={`${id}-e`}
          name="contact_email"
          type="email"
          required
          maxLength={254}
          aria-describedby={`${id}-eh`}
          defaultValue={profile.contact.email}
        />
        <p id={`${id}-eh`} className="text-xs text-muted-foreground">
          This does not change the address you sign in with.
        </p>
      </div>
      <div className="space-y-1">
        <Label htmlFor={`${id}-p`}>Contact phone (optional)</Label>
        <Input
          id={`${id}-p`}
          name="contact_phone"
          type="tel"
          maxLength={33}
          pattern="[+\(]?[0-9][0-9 \(\)\-]{3,30}[0-9]"
          title="Digits, spaces, brackets and dashes, for example +91 98765 43210"
          defaultValue={profile.contact.phone ?? ""}
        />
      </div>
      <Button type="submit" disabled={pending} aria-busy={pending}>
        Save changes
      </Button>
      <div aria-live="polite">{message(outcome)}</div>
    </form>
  );
}
