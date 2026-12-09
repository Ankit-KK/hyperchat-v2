import type { ReactNode } from "react";
import { SiteFooter, SiteHeader } from "../../components/site-shell";
import { serverApi } from "../../lib/api";
import { ContactBlock } from "./contact-block";

/**
 * The public host's frame: the website's logo, menu and footer links (same site, so plain paths), and the contact block
 * from GET /api/v1/public/config (anything missing is hidden).
 */
export default async function PublicLayout({ children }: { children: ReactNode }) {
  const config = await serverApi().get("/api/v1/public/config");
  return (
    <>
      <SiteHeader home="" menu />
      {children}
      <SiteFooter home="">
        <ContactBlock contact={config.ok ? config.data.contact : null} />
      </SiteFooter>
    </>
  );
}
