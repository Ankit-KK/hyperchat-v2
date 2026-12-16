import { AcceptInvite } from "../link-forms";
import { one, type Search } from "../params";

/** auth. host /invite: the link in an invitation email (backend auth/service.py, admin/applications.py). */
export default async function Page({ searchParams }: { searchParams: Search }) {
  return <AcceptInvite token={one((await searchParams).token)} />;
}
