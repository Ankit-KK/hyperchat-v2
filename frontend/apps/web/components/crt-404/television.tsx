"use client";

import { useEffect, useState, type ComponentType } from "react";
import type { PhosphorCrt404Props } from "./phosphor-crt-404";

/** The television's height; the space is held before it loads, so nothing on the page moves when it arrives. */
export const TV_HEIGHT = "min(70svh, 560px)";

/**
 * The 404 television, loaded only after the page has mounted and as its own chunk. Next preloads this loader (about
 * 640 bytes, the import below and nothing else) on every page of the public host, because it renders the root
 * not-found ahead of time; the television's own JavaScript and CSS load only on a not-found page (accepted by the
 * coordinator 2026-12-08). Without JavaScript, or if the load fails, nothing is drawn: the page's own heading, text and
 * links stand alone. Decoration only: aria-hidden.
 */
export function Television(props: PhosphorCrt404Props) {
  const [Set, setSet] = useState<ComponentType<PhosphorCrt404Props> | null>(null);
  useEffect(() => {
    let live = true;
    // A failed load leaves the empty frame: the text and the way home are server HTML and need nothing from here.
    void import("./phosphor-crt-404").then((m) => live && setSet(() => m.default)).catch(() => {});
    return () => {
      live = false;
    };
  }, []);
  return (
    <div aria-hidden="true" className="mt-10 overflow-hidden rounded-[10px]" style={{ height: TV_HEIGHT }}>
      {Set && <Set {...props} height={TV_HEIGHT} />}
    </div>
  );
}
