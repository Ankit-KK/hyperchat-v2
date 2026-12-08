import type { Metadata } from "next";
import { AuthCard } from "../../../components/forms";
import { ApplyForm } from "./apply-form";

// The website's pages, forwarded on this host (lib/marketing.ts): never Next routes, so never client navigation.
const WEBSITE = { terms: "/terms-and-conditions", privacy: "/privacy-policy" } as const;

export const metadata: Metadata = { title: "Apply as a creator — HyperChat" };

/**
 * Public host /apply: the creator application, in the account pages' frame (the website's signup design; its heading
 * as the owner approved). The terms and privacy links are the website's pages on this same host.
 */
export default function Page() {
  return (
    <AuthCard eyebrow="HyperChat / Creator application" title="Your next chapter, with your community.">
      <p className="text-sm leading-relaxed">
        Tell us who you are and where you stream. We email you a link to confirm your address, then review
        your application and email you if it is approved.
      </p>
      <p className="text-sm leading-relaxed">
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
      <ApplyForm />
    </AuthCard>
  );
}
