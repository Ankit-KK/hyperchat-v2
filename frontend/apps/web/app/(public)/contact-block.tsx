import type { Schemas } from "@hyperchat/api-client";

/** The contact block from GET /api/v1/public/config (D5). Every field may be empty: show only what is set. */
export function ContactBlock({ contact }: { contact: Schemas["PublicContact"] | null }) {
  if (!contact || !(contact.name || contact.email || contact.phones.length > 0 || contact.discord_url))
    return null;
  return (
    <address className="not-italic" aria-label="Contact">
      {/* Inter, as the footer's other group headings (the base style would set h2 in the display face). */}
      <h2 className="mb-2 font-sans text-sm font-medium tracking-normal text-foreground">Contact</h2>
      {contact.name && <p>{contact.name}</p>}
      {contact.email && (
        <p>
          <a className="underline" href={`mailto:${contact.email}`}>
            {contact.email}
          </a>
        </p>
      )}
      {contact.phones.map((phone) => (
        <p key={phone}>
          <a className="underline" href={`tel:${phone.replace(/\s+/g, "")}`}>
            {phone}
          </a>
        </p>
      ))}
      {contact.discord_url && (
        <p>
          <a className="underline" href={contact.discord_url} rel="noopener noreferrer">
            Discord
          </a>
        </p>
      )}
    </address>
  );
}
