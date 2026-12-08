"use client";

import { useEffect, useRef, type ReactNode } from "react";

/**
 * The website's phone menu (hyperchat-frontend src/components/Navigation.tsx at 57a072f119, row F1): one header row
 * with a Menu button below `sm`. A <details> disclosure, so the links work without JavaScript; Escape closes it and
 * returns focus to the button.
 */
export function PhoneMenu({ children }: { children: ReactNode }) {
  const menu = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const details = menu.current;
    if (!details) return;
    const escape = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || !details.open) return;
      details.open = false;
      details.querySelector("summary")?.focus();
    };
    details.addEventListener("keydown", escape);
    return () => details.removeEventListener("keydown", escape);
  }, []);
  return (
    <details ref={menu} className="relative sm:hidden">
      <summary className="flex min-h-11 cursor-pointer list-none items-center rounded-md border border-border px-3 text-sm [&::-webkit-details-marker]:hidden">
        Menu
      </summary>
      <div className="absolute right-0 z-20 mt-2 min-w-44 rounded-[10px] border border-border bg-background p-2 shadow-lg">
        {children}
      </div>
    </details>
  );
}
