import type { Metadata } from "next";
import { AgencyApplicationForm } from "./agency-form";

// The website's pages, forwarded on this host (lib/marketing.ts): never Next routes, so never client navigation.
const WEBSITE = { program: "/partner-program", privacy: "/privacy-policy" } as const;

export const metadata: Metadata = { title: "Apply to the Partner Program — HyperChat" };

/**
 * Public host /partner-program/apply: two segments, so never a creator page and never a marketing path (the website
 * owns only the exact /partner-program), and no slug needs reserving.
 */
export default function Page() {
  return (
    <main className="mx-auto max-w-md px-4 py-16">
      <h1 className="text-2xl font-semibold">Apply to the Partner Program</h1>
      <p className="mt-4 text-sm">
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
      <div className="mt-6">
        <AgencyApplicationForm />
      </div>
    </main>
  );
}
