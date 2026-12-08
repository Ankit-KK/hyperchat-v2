import * as DialogPrimitive from "@radix-ui/react-dialog";
import { useRef, type ComponentProps } from "react";
import { cn } from "../cn";

/*
 * A modal dialog (Radix): focus moves into it and stays there, Escape and the close button dismiss it, and focus
 * returns to the trigger. Every dialog needs a DialogTitle (its accessible name) and should have a DialogDescription.
 */
export const Dialog = DialogPrimitive.Root;
export const DialogTrigger = DialogPrimitive.Trigger;
export const DialogClose = DialogPrimitive.Close;

/**
 * `layout="sheet"` (the website's donation prototype, components/Overlay.tsx at 57a072f119): a sheet rising from the
 * bottom on phones, a centred window from `sm` up. Both layouts have a maximum height and scroll inside, so a long form
 * is never cut off. Closing keeps the caller's state (a draft stays as it was).
 *
 * Focus on close: a dialog opened without a DialogTrigger (a controlled one) has nothing for Radix to return focus to,
 * so the element focused when it opened gets it back. A caller's own onCloseAutoFocus runs first and wins if it calls
 * preventDefault (the review sheet returns to Send).
 */
export function DialogContent({
  className,
  children,
  closeLabel = "Close",
  layout = "center",
  onOpenAutoFocus,
  onCloseAutoFocus,
  ...props
}: ComponentProps<typeof DialogPrimitive.Content> & { closeLabel?: string; layout?: "center" | "sheet" }) {
  const opener = useRef<HTMLElement | null>(null);
  return (
    <DialogPrimitive.Portal>
      <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-overlay" />
      <DialogPrimitive.Content
        className={cn(
          // z-50: above any sticky page element (a sticky action bar must never cover a dialog)
          "fixed z-50 w-full overflow-y-auto border border-border bg-background p-6 shadow-lg",
          layout === "center" &&
            "left-1/2 top-1/2 max-h-[90svh] max-w-lg -translate-x-1/2 -translate-y-1/2 rounded-lg",
          layout === "sheet" &&
            "hc-sheet inset-x-0 bottom-0 max-h-[85svh] rounded-t-lg sm:inset-x-auto sm:bottom-auto sm:left-1/2 " +
              "sm:top-1/2 sm:max-h-[90svh] sm:max-w-lg sm:-translate-x-1/2 sm:-translate-y-1/2 sm:rounded-lg",
          className,
        )}
        {...props}
        onOpenAutoFocus={(event) => {
          const active = document.activeElement;
          opener.current = active instanceof HTMLElement && active !== document.body ? active : null;
          onOpenAutoFocus?.(event);
        }}
        onCloseAutoFocus={(event) => {
          onCloseAutoFocus?.(event);
          if (event.defaultPrevented || !opener.current?.isConnected) return;
          event.preventDefault();
          opener.current.focus();
        }}
      >
        {children}
        <DialogPrimitive.Close
          className="absolute right-4 top-4 rounded-sm px-2 text-sm focus-visible:outline-2 focus-visible:outline-ring"
          aria-label={closeLabel}
        >
          <span aria-hidden="true">×</span>
        </DialogPrimitive.Close>
      </DialogPrimitive.Content>
    </DialogPrimitive.Portal>
  );
}

export function DialogTitle({ className, ...props }: ComponentProps<typeof DialogPrimitive.Title>) {
  return <DialogPrimitive.Title className={cn("text-lg font-semibold", className)} {...props} />;
}

export function DialogDescription({
  className,
  ...props
}: ComponentProps<typeof DialogPrimitive.Description>) {
  return (
    <DialogPrimitive.Description className={cn("text-sm text-muted-foreground", className)} {...props} />
  );
}
