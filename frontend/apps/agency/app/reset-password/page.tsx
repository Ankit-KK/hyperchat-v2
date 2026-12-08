import { ResetPassword } from "./reset-form";

type Search = Promise<Record<string, string | string[] | undefined>>;

/** /reset-password?token=: the owner reset link HyperChat emails (backend app/agency/auth.py, migration 0079). */
export default async function Page({ searchParams }: { searchParams: Search }) {
  const token = (await searchParams).token;
  return <ResetPassword token={typeof token === "string" ? token : undefined} />;
}
