"use client";

import { useId } from "react";
import { termsHref, type ViewerTermsDocument } from "./viewer-terms";

/**
 * The donor's confirmation of the Viewer Interaction Terms: its own box, unticked until the donor ticks it, covering
 * these terms only (the Privacy Policy is a separate notice, never part of it). Presentation only: state and rules
 * are viewer-terms.ts.
 */
export function ViewerTermsBox({
  doc,
  checked,
  onChange,
}: {
  doc: ViewerTermsDocument;
  checked: boolean;
  onChange: (checked: boolean) => void;
}) {
  const id = useId();
  return (
    <div className="flex items-start gap-2 text-sm">
      <input
        id={id}
        type="checkbox"
        name="viewer_terms"
        required
        checked={checked}
        onChange={(event) => onChange(event.target.checked)}
        className="mt-1"
      />
      <label htmlFor={id}>
        I agree to the{" "}
        <a href={termsHref(doc)} target="_blank" rel="noopener" className="underline">
          Viewer Interaction Terms
        </a>{" "}
        (version {doc.version}).
      </label>
    </div>
  );
}
