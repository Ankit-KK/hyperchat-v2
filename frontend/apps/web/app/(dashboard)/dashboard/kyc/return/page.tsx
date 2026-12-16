import type { Metadata } from "next";
import { KycReturn } from "../../onboarding";

export const metadata: Metadata = { title: "Identity verification" };

/** dashboard host /kyc/return: where Didit sends the creator back (KycService.start's callback). */
export default function KycReturnPage() {
  return <KycReturn />;
}
