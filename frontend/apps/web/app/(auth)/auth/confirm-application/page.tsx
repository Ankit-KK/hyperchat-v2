import { ConfirmApplication } from "../link-forms";
import { one, type Search } from "../params";

/** auth. host /confirm-application: the link a creator application sends (backend routers/signups.py). */
export default async function Page({ searchParams }: { searchParams: Search }) {
  return <ConfirmApplication token={one((await searchParams).token)} />;
}
