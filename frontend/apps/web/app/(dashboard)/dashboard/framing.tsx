"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useId, useState } from "react";

export type Crop = Record<"crop_x" | "crop_y" | "crop_width" | "crop_height", number>;
type Size = { width: number; height: number };
type Choice = { zoom: number; x: number; y: number }; // each 0 to 100
const MIN: Size = { width: 1920, height: 1080 }; // backend/app/onboarding/images.py BACKGROUND_MIN

/** How many 16 x 9 pixel units the picture holds. */
const units = (size: Size) => Math.floor(Math.min(size.width / 16, size.height / 9));

/**
 * The 16:9 part of the picture for these slider positions, in source pixels; null when the picture is too small.
 * Whole units of 16 x 9: the API (_background_box) then keeps the rectangle exactly as the preview shows it.
 */
export function framing(size: Size, { zoom, x, y }: Choice): Crop | null {
  const most = units(size);
  const least = units(MIN);
  if (most < least) return null;
  const kept = Math.round(most - ((most - least) * zoom) / 100);
  const [width, height] = [kept * 16, kept * 9];
  return {
    crop_x: Math.round(((size.width - width) * x) / 100),
    crop_y: Math.round(((size.height - height) * y) / 100),
    crop_width: width,
    crop_height: height,
  };
}

/** Choose the part of a new background to keep. The browser's size already has the photo's rotation, as the API's. */
export function Framing({
  url,
  pending,
  onSave,
  onCancel,
}: {
  url: string;
  pending: boolean;
  onSave: (crop: Crop) => void;
  onCancel: () => void;
}) {
  const id = useId();
  const [size, setSize] = useState<Size | "unreadable" | null>(null);
  const [choice, setChoice] = useState<Choice>({ zoom: 0, x: 50, y: 50 });
  const known = size !== null && size !== "unreadable" ? size : null;
  const crop = known && framing(known, choice);
  const slider = (key: keyof Choice, label: string, useful: boolean) => (
    <div className="flex flex-col gap-1">
      <label htmlFor={`${id}-${key}`} className="text-sm">
        {label}
      </label>
      <input
        id={`${id}-${key}`}
        type="range"
        min={0}
        max={100}
        value={choice[key]}
        disabled={pending || !useful}
        onChange={(e) => setChoice((c) => ({ ...c, [key]: Number(e.target.value) }))}
        className="w-full accent-primary"
      />
    </div>
  );
  return (
    <fieldset className="space-y-3">
      <legend className="text-sm font-medium">Choose the part to show</legend>
      <div className="relative aspect-video w-full overflow-hidden rounded-md border border-border bg-muted">
        {/* eslint-disable-next-line @next/next/no-img-element -- a local file, not a page asset */}
        <img
          src={url}
          alt="Preview of your background"
          onLoad={(e) =>
            setSize({ width: e.currentTarget.naturalWidth, height: e.currentTarget.naturalHeight })
          }
          onError={() => setSize("unreadable")}
          className="absolute max-w-none"
          style={
            known && crop
              ? {
                  width: `${(known.width / crop.crop_width) * 100}%`,
                  left: `${(-crop.crop_x / crop.crop_width) * 100}%`,
                  top: `${(-crop.crop_y / crop.crop_height) * 100}%`,
                }
              : { width: "100%" }
          }
        />
      </div>
      {size === "unreadable" && <Alert tone="error">This picture cannot be read. Choose another one.</Alert>}
      {known && !crop && (
        <Alert tone="error">
          This picture is too small: {known.width} × {known.height} pixels. A background needs at least{" "}
          {MIN.width} × {MIN.height}.
        </Alert>
      )}
      {known && crop && (
        <>
          {slider("zoom", "Zoom", units(known) > units(MIN))}
          {slider("x", "Left to right", known.width > crop.crop_width)}
          {slider("y", "Top to bottom", known.height > crop.crop_height)}
        </>
      )}
      <div className="flex flex-wrap gap-2">
        {crop && (
          <Button type="button" size="sm" disabled={pending} onClick={() => onSave(crop)}>
            Save background image
          </Button>
        )}
        <Button type="button" size="sm" variant="secondary" disabled={pending} onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </fieldset>
  );
}
