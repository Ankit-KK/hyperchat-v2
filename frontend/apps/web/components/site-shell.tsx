/**
 * The official website's frame on V2's pages, so moving between hyperchat.space and V2 feels like one site (owner
 * decision 2026-12-08). Names, targets and the logo come from github.com/Ankit-KK/hyperchat-frontend at 57a072f1:
 * src/components/Navigation.tsx, src/components/ui/pushpin-tear-footer.tsx and src/assets/brand/hyperchat-intro.svg
 * (with src/lib/brand.ts's colours for charcoal surfaces). Its animations, mascot and footer characters are not copied.
 * Every target is a website page V2 forwards (lib/marketing.ts; site-shell.test.tsx checks that).
 */
import { PhoneMenu } from "./phone-menu";

export const MENU = [
  { href: "/features", text: "Features" },
  { href: "/creators", text: "For creators" },
  { href: "/company", text: "Company" },
  { href: "/whats-new", text: "What’s new" },
  { href: "/support", text: "Support" },
] as const;

/** The website's footer groups. "Email the team" is left out: the contact block shows the configured address. */
export const FOOTER_GROUPS = [
  {
    title: "Explore",
    links: [
      ["Home", "/"],
      ["Features", "/features"],
      ["What’s new", "/whats-new"],
      ["For creators", "/creators"],
    ],
  },
  {
    title: "Get in touch",
    links: [
      ["Company", "/company"],
      ["Partner program", "/partner-program"],
      ["Support", "/support"],
    ],
  },
  {
    title: "Policies",
    links: [
      ["Privacy", "/privacy-policy"],
      ["Creator Terms", "/terms-and-conditions"],
      ["Viewer Terms", "/viewer-terms"],
      ["Refunds", "/cancellation-refunds"],
    ],
  },
] as const;

/** The HyperChat wordmark: the website's lettering in its header colours (decorative here; the link carries the name). */
export function Wordmark({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 750 104" aria-hidden="true" focusable="false" className={className}>
      <defs>
        <linearGradient id="hc-wordmark-warm" gradientUnits="userSpaceOnUse" x1="0" y1="52" x2="750" y2="52">
          <stop offset="0" stopColor="#8C847B" />
          <stop offset=".5" stopColor="#D7CBB9" />
          <stop offset="1" stopColor="#B8702F" />
        </linearGradient>
      </defs>
      <g fill="url(#hc-wordmark-warm)" fillRule="evenodd">
        <path d="M0 0h18v31h52V0h18v82H70V49H18v33H0Z" />
        <path d="M100 20h17v36q0 9 10 9h35V20h17v57q0 27-28 27h-45l10-17h35q11 0 11-10h-36q-26 0-26-25Z" />
        <path d="M191 20h49q30 0 30 31t-30 31h-32v22h-17Zm17 17v28h30q15 0 15-14t-15-14Z" />
        <path d="M311 20h23q27 0 27 24v12h-62q2 10 15 10h44l-10 16h-35q-32 0-32-31t30-31Zm-12 22h45q-1-7-12-7h-18q-12 0-15 7Z" />
        <path d="M373 82V47q0-27 28-27h28l-10 17h-17q-12 0-12 12v33Z" />
        <path d="M473 0h52l-10 18h-40q-20 0-20 23t20 23h50l-10 18h-42q-36 0-36-41t36-41Z" />
        <path d="M537 0h17v20h32q28 0 28 28v34h-17V49q0-12-12-12h-31v45h-17Z" />
        <path d="M626 20h44q29 0 29 26v36h-49q-27 0-27-22t27-22h31q-2-3-12-3h-34Zm24 33q-10 0-10 7t10 7h32V53Z" />
        <path d="M712 4l17-4v20h21l-9 17h-12v19q0 10 10 10h11l-9 16h-7q-22 0-22-25V37h-9V20h9Z" />
      </g>
    </svg>
  );
}

/**
 * `home`: the website's address. "" on the public host (same site: plain paths); the public host's full origin on
 * auth. and dashboard.; null when it is unknown (an unmapped host), so no link leads to a page this host does not serve.
 * `menu`: the website's main menu, public host only.
 */
export function SiteHeader({ home, menu = false }: { home: string | null; menu?: boolean }) {
  const logo = <Wordmark className="h-6 w-auto sm:h-7" />;
  return (
    <header className="border-b border-border">
      <div className="mx-auto flex max-w-5xl items-center justify-between gap-x-6 gap-y-3 px-4 py-3 sm:flex-wrap sm:py-4">
        {home === null ? (
          <span role="img" aria-label="HyperChat">
            {logo}
          </span>
        ) : (
          <a href={`${home}/`} aria-label="HyperChat home" className="rounded-sm">
            {logo}
          </a>
        )}
        {menu && home !== null && (
          <>
            {/* Phones: one row, the links behind Menu (F1). From sm: the links in the row, as before. */}
            <PhoneMenu>
              <div>
                <ul className="flex flex-col text-sm">
                  {MENU.map((link) => (
                    <li key={link.href}>
                      <a
                        href={`${home}${link.href}`}
                        className="block rounded-md px-3 py-2 text-muted-foreground hover:bg-muted hover:text-foreground"
                      >
                        {link.text}
                      </a>
                    </li>
                  ))}
                </ul>
              </div>
            </PhoneMenu>
            <nav aria-label="Main navigation" className="hidden sm:block">
              <ul className="flex flex-wrap gap-x-5 gap-y-2 text-sm">
                {MENU.map((link) => (
                  <li key={link.href}>
                    <a href={`${home}${link.href}`} className="text-muted-foreground hover:text-foreground">
                      {link.text}
                    </a>
                  </li>
                ))}
              </ul>
            </nav>
          </>
        )}
      </div>
    </header>
  );
}

/** The website's footer links, company line and copyright; `children` adds the API's contact block. */
export function SiteFooter({ home, children }: { home: string; children?: React.ReactNode }) {
  return (
    <footer className="mt-16 border-t border-border">
      <div className="mx-auto grid max-w-5xl gap-8 px-4 py-10 text-sm sm:grid-cols-4">
        <div className="space-y-3 text-muted-foreground">
          {children}
          <p>HyperChat is a product of Streamheart Private Limited.</p>
        </div>
        {FOOTER_GROUPS.map((group) => (
          <nav key={group.title} aria-label={`Footer ${group.title}`}>
            <p className="mb-2 font-medium">{group.title}</p>
            <ul className="space-y-1">
              {group.links.map(([label, href]) => (
                <li key={label}>
                  <a href={`${home}${href}`} className="text-muted-foreground hover:text-foreground">
                    {label}
                  </a>
                </li>
              ))}
            </ul>
          </nav>
        ))}
      </div>
      <div className="mx-auto flex max-w-5xl justify-between px-4 pb-8 text-xs text-muted-foreground">
        <span>© {new Date().getFullYear()} HyperChat</span>
        <a href={`${home}/support`} className="hover:text-foreground">
          Here to help
        </a>
      </div>
    </footer>
  );
}
