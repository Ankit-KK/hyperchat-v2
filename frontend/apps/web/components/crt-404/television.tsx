"use client";

import { useEffect, useState, type ComponentType } from "react";
import type { PhosphorCrt404Props } from "./phosphor-crt-404";

/** The television's height; the space is held before it loads, so nothing on the page moves when it arrives. */
export const TV_HEIGHT = "min(70svh, 560px)";
/** The set plus its pause button's row (mt-3 + h-8 in television-set.tsx). */
const SET_HEIGHT = `calc(${TV_HEIGHT} + 2.75rem)`;

/**
 * The 404 television, loaded only after the page has mounted and as its own chunk. Next preloads this loader (about
 * 650 bytes, the import below and nothing else) on every page of the public host, because it renders the root
 * not-found ahead of time; the television's own JavaScript and CSS, its pause button included, load only on a
 * not-found page (accepted by the coordinator 2026-12-08). Without JavaScript, or if the load fails, nothing is drawn:
 * the page's own heading, text and links stand alone.
 */
export function Television(props: PhosphorCrt404Props) {
  const [Set, setSet] = useState<ComponentType<PhosphorCrt404Props> | null>(null);
  useEffect(() => {
    let live = true;
    // A failed load leaves the empty space: the text and the way home are server HTML and need nothing from here.
    void import("./television-set").then((m) => live && setSet(() => m.default)).catch(() => {});
    return () => {
      live = false;
    };
  }, []);
  return (
    <div className="mt-10" style={{ height: SET_HEIGHT }}>
      {Set && <Set {...props} />}
    </div>
  );
}
