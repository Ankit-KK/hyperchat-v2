import type { Metadata } from "next";
import { AgencyApplicationForm } from "./agency-form";

// The website's pages, forwarded on this host (lib/marketing.ts): never Next routes, so never client navigation.
const WEBSITE = { program: "/partner-program", privacy: "/privacy-policy" } as const;

export const metadata: Metadata = { title: "Apply to the Partner Program — HyperChat" };

/**
 * Public host /partner-program/apply: two segments, so never a creator page and never a marketing path (the website
 * owns only the exact /partner-program), and no slug needs reserving. The website's partner-application section
 * (PartnerProgramPage.css at 57a072f119): the heading beside the form on sand, with the ivory card's light tokens.
 */
export default function Page() {
  return (
    <main className="hc-partner hc-surface-ivory">
      {/* The same column as the header and footer (max-w-5xl, px-4). */}
      <div className="hc-partner-inner mx-auto max-w-5xl px-4">
        <div className="hc-partner-heading">
          <p className="hc-eyebrow">HyperChat / Partner Program</p>
          <h1 className="hc-auth-title">Apply to the Partner Program</h1>
          <p>
            For agencies and organizations that work with creators. Read about the program on the{" "}
            <a className="underline" href={WEBSITE.program}>
              Partner Program page
            </a>{" "}
            and how HyperChat uses these details in the{" "}
            <a className="underline" href={WEBSITE.privacy}>
              Privacy Policy
            </a>
            .
          </p>
        </div>
        {/* No public route publishes the Partner Program terms yet, so applications are not open. */}
        <AgencyApplicationForm terms={null} />
      </div>
    </main>
  );
}
