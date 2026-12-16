import type { ComponentProps, ReactNode } from "react";
import { cn } from "../cn";

/**
 * A round button holding only an icon (the website's `.round-tool-button` / `.icon-button`, in V2 tokens). `label` is
 * required: it is the button's accessible name, since the icon itself is hidden from assistive technology.
 */
export function IconButton({
  label,
  children,
  className,
  type,
  ...props
}: Omit<ComponentProps<"button">, "aria-label" | "children"> & { label: string; children: ReactNode }) {
  return (
    <button
      type={type ?? "button"}
      aria-label={label}
      title={label} // sighted mouse users see the name too (an icon alone is not always obvious)
      className={cn(
        "inline-grid size-11 shrink-0 place-items-center rounded-full border border-border/70 bg-foreground/5",
        "text-foreground transition-colors hover:bg-muted disabled:cursor-not-allowed disabled:opacity-50",
        "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring",
        className,
      )}
      {...props}
    >
      <span aria-hidden="true" className="contents">
        {children}
      </span>
    </button>
  );
}
