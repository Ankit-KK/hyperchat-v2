import { useSyncExternalStore } from "react";

/**
 * The creator page's phone layout: narrow screens, and short ones up to tablet width (a phone in landscape, 844x390 or
 * 932x430). globals.css holds the same two queries (@custom-variant phone / roomy); phone.test.ts checks they match.
 */
export const PHONE = "(max-width: 767px), (max-height: 500px) and (max-width: 1023px)";
/** Its exact complement: everything else gets the two-area layout. */
export const ROOMY = "(min-width: 768px) and (min-height: 501px), (min-width: 1024px)";

/** True where PHONE matches. False on the server and where matchMedia is missing. */
export function usePhone(): boolean {
  return useSyncExternalStore(
    (changed) => {
      if (typeof window.matchMedia !== "function") return () => {};
      const query = window.matchMedia(PHONE);
      query.addEventListener("change", changed);
      return () => query.removeEventListener("change", changed);
    },
    () => typeof window.matchMedia === "function" && window.matchMedia(PHONE).matches,
    () => false,
  );
}
