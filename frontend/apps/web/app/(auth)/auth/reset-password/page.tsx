import { ResetPassword } from "../link-forms";
import { one, type Search } from "../params";

/** auth. host /reset-password: the link in the password-reset email (backend auth/service.py). */
export default async function Page({ searchParams }: { searchParams: Search }) {
  return <ResetPassword token={one((await searchParams).token)} />;
}
