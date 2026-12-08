import type { Metadata } from "next";
import { ApplyForm } from "./apply-form";

// The website's pages, forwarded on this host (lib/marketing.ts): never Next routes, so never client navigation.
const WEBSITE = { terms: "/terms-and-conditions", privacy: "/privacy-policy" } as const;

export const metadata: Metadata = { title: "Apply as a creator — HyperChat" };

/**
 * Public host /apply: the creator application. The terms and privacy links are the website's pages on this same host
 * (the marketing allow-list in lib/marketing.ts).
 */
export default function Page() {
  return (
    <main className="mx-auto max-w-md px-4 py-16">
      <h1 className="text-2xl font-semibold">Apply as a creator</h1>
      <p className="mt-4 text-sm">
        Tell us who you are and where you stream. We email you a link to confirm your address, then review
        your application and email you if it is approved.
      </p>
      <p className="mt-2 text-sm">
        Before you apply, read the{" "}
        <a className="underline" href={WEBSITE.terms}>
          Creator Terms
        </a>{" "}
        and the{" "}
        <a className="underline" href={WEBSITE.privacy}>
          Privacy Policy
        </a>
        .
      </p>
      <div className="mt-6">
        <ApplyForm />
      </div>
    </main>
  );
}
