import { one, type Search } from "./params";
import { SignIn } from "./sign-in";

/** auth. host "/": password and Google sign-in. `?next=` is a dashboard path; `?error=` comes from Google sign-in. */
export default async function AuthPage({ searchParams }: { searchParams: Search }) {
  const params = await searchParams;
  return <SignIn error={one(params.error)} next={one(params.next)} />;
}
