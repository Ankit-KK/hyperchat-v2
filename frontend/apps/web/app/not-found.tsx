import { headers } from "next/headers";
import { OffAir } from "../components/crt-404/off-air";
import { hostMap, zoneFor } from "../lib/hosts";

/**
 * Every unmatched address, on every host, and every unknown or inactive creator (the creator page calls notFound()
 * and there is deliberately no not-found file in its segment: one there would be preloaded with every creator page,
 * its television loader included). The public host gets the website's off-air page with the 404 television
 * (component reuse F4); the auth, dashboard and overlay hosts keep the plain page. The status stays 404, and the
 * page never says why something is missing.
 */
export default async function NotFound() {
  if (zoneFor((await headers()).get("host"), hostMap()) === "public") {
    return (
      <OffAir
        title="Stream not found"
        text="This channel is off air. The creator may have moved, or the link may be mistyped."
        messages={["STREAM NOT FOUND", "SIGNAL LOST", "TRY ANOTHER CHANNEL", "BACK TO LIVE MOMENTS"]}
      />
    );
  }
  return (
    <main className="mx-auto max-w-xl p-8">
      <h1 className="text-2xl font-semibold">Page not found</h1>
      <p className="mt-2 text-muted-foreground">There is nothing at this address.</p>
    </main>
  );
}
