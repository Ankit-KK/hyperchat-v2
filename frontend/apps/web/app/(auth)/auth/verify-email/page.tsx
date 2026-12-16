import { VerifyEmail } from "../link-forms";
import { one, type Search } from "../params";

/** auth. host /verify-email: the link in the email-confirmation email (backend auth/service.py). */
export default async function Page({ searchParams }: { searchParams: Search }) {
  return <VerifyEmail token={one((await searchParams).token)} />;
}
