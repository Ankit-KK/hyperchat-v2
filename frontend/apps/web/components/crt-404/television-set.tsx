"use client";

import { useEffect, useState } from "react";
import PhosphorCrt404, { type PhosphorCrt404Props } from "./phosphor-crt-404";
import { TV_HEIGHT } from "./television";

/**
 * The television and its pause button (WCAG 2.2.2: the set moves without end beside the page's text). Loaded as the
 * television's own chunk, so the button exists only once the set has loaded: never without JavaScript or after a
 * failed load. With reduced motion the set is already still and the button is left out; its row keeps its space.
 */
export default function TelevisionSet(props: PhosphorCrt404Props) {
  const [paused, setPaused] = useState(false);
  const [reduced, setReduced] = useState(true); // until read: never flash a button reduced motion would remove
  useEffect(() => {
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    const read = () => setReduced(mq.matches);
    read();
    mq.addEventListener("change", read);
    return () => mq.removeEventListener("change", read);
  }, []);
  return (
    <>
      <div aria-hidden="true" className="overflow-hidden rounded-[10px]" style={{ height: TV_HEIGHT }}>
        <PhosphorCrt404 {...props} paused={paused} height={TV_HEIGHT} />
      </div>
      <div className="mt-3 h-8">
        {!reduced && (
          // The house Button's secondary small look, written out: importing @hyperchat/ui here would add its 64 KB
          // shared chunk to the 404 page for one button.
          <button
            type="button"
            onClick={() => setPaused((p) => !p)}
            className="inline-flex h-8 items-center justify-center rounded-md border border-border bg-background px-3 text-sm font-medium transition-colors hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
          >
            {paused ? "Play animation" : "Pause animation"}
          </button>
        )}
      </div>
    </>
  );
}
