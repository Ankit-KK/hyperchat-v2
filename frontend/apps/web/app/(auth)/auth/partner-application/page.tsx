import { PartnerApplicationStatus } from "../link-forms";
import { one, type Search } from "../params";

/** auth. host /partner-application: the link in the Partner Program application emails (backend email_delivery.py). */
export default async function Page({ searchParams }: { searchParams: Search }) {
  return <PartnerApplicationStatus token={one((await searchParams).token)} />;
}
