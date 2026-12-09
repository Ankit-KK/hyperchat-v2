import { AcceptInvite } from "./accept-form";

type Search = Promise<Record<string, string | string[] | undefined>>;

/** /accept-invite?token=: the owner invitation link HyperChat emails (backend routers/agency_portal.py). */
export default async function Page({ searchParams }: { searchParams: Search }) {
  const token = (await searchParams).token;
  return <AcceptInvite token={typeof token === "string" ? token : undefined} />;
}
