import { headers } from "next/headers";
import type { ReactNode } from "react";
import { PublicOriginProvider } from "../../components/public-origin";
import { SiteHeader } from "../../components/site-shell";
import { hostMap, publicOriginFor } from "../../lib/hosts";

/** The website's logo, linking to the public host by its full address (this is another host). */
export default async function DashboardLayout({ children }: { children: ReactNode }) {
  const home = publicOriginFor((await headers()).get("host"), hostMap());
  return (
    <>
      <SiteHeader home={home} />
      <PublicOriginProvider value={home}>{children}</PublicOriginProvider>
    </>
  );
}
