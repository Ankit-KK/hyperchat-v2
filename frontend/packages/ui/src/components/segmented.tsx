import type { ReactNode } from "react";
import { cn } from "../cn";

/** `short`: the visible label below `xl` (phones, tablets, narrow form cards); the full `label` stays the accessible name. */
export type Segment<T extends string> = {
  value: T;
  label: string;
  short?: string;
  icon?: ReactNode;
  disabled?: boolean;
};

/**
 * A segmented switch (the website's `.segmented-control`, hyperchat-frontend src/styles.css at 57a072f119, redrawn in
 * V2 tokens) built on native radio buttons: arrow keys, Tab and screen readers behave as for any radio group, and the
 * group's name is the visually hidden legend. Segments wrap onto a new line when there are many (six donation kinds).
 */
export function Segmented<T extends string>({
  legend,
  name,
  value,
  options,
  onChange,
  className,
}: {
  legend: string;
  name: string;
  value: T;
  options: readonly Segment<T>[];
  onChange: (value: T) => void;
  className?: string;
}) {
  return (
    <fieldset className={cn("flex flex-wrap gap-1 rounded-[10px] border border-border/60 p-1", className)}>
      <legend className="sr-only">{legend}</legend>
      {options.map((o) => (
        <label key={o.value} className="relative flex min-w-0 flex-1 basis-24">
          <input
            type="radio"
            name={name}
            value={o.value}
            checked={value === o.value}
            disabled={o.disabled}
            onChange={() => onChange(o.value)}
            aria-label={o.short ? o.label : undefined}
            className="peer sr-only"
          />
          <span
            className={cn(
              // Equal heights (the label stretches), icons in one column, the page's corner radius.
              "flex min-h-11 w-full cursor-pointer items-center gap-2 rounded-[7px] px-3 py-2 text-left text-sm",
              "text-accent transition-colors hover:bg-muted",
              // hover: before checked, so a hovered checked segment keeps its own colours (readable)
              "peer-checked:bg-accent peer-checked:text-background peer-checked:hover:bg-accent",
              "peer-focus-visible:outline-2 peer-focus-visible:outline-offset-2 peer-focus-visible:outline-ring",
              "peer-disabled:cursor-not-allowed peer-disabled:opacity-50",
            )}
          >
            {o.icon && (
              <span aria-hidden="true" className="shrink-0">
                {o.icon}
              </span>
            )}
            {o.short ? (
              <>
                <span className="xl:hidden">{o.short}</span>
                <span className="hidden xl:inline">{o.label}</span>
              </>
            ) : (
              o.label
            )}
          </span>
        </label>
      ))}
    </fieldset>
  );
}
