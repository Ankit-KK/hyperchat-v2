"use client";

import { Alert } from "@hyperchat/ui";
import { useEffect, useId, useRef, useState } from "react";
import { FILE_INPUT, failure, type Outcome } from "../../../components/forms";
import { creatorApi, type CreatorRef, type CurrentImage, type ImageKind } from "./creator-api";
import { Framing, type Crop } from "./framing";

/** The API's rules (backend/app/onboarding/images.py SPECS): checked here for the creator, and again there. */
export const IMAGE_RULES: Record<ImageKind, { label: string; maxBytes: number; hint: string }> = {
  profile: { label: "Profile picture", maxBytes: 5 * 1024 * 1024, hint: "JPG, PNG or WebP, up to 5 MB." },
  background: {
    label: "Background image",
    maxBytes: 10 * 1024 * 1024,
    hint: "JPG, PNG or WebP, up to 10 MB, at least 1920 × 1080 pixels. You choose the 16:9 part to show.",
  },
};
const TYPES = ["image/jpeg", "image/png", "image/webp"];

export function imageFileProblem(kind: ImageKind, file: File): string | null {
  if (!TYPES.includes(file.type)) return "Choose a JPG, PNG or WebP picture.";
  if (file.size === 0) return "The picture is empty.";
  if (file.size > IMAGE_RULES[kind].maxBytes) return `The picture is too large. ${IMAGE_RULES[kind].hint}`;
  return null;
}

/** The creator's profile picture and background: shown as the API has them, replaced by a new upload. */
export function Images({ creator }: { creator: CreatorRef }) {
  const [images, setImages] = useState<Record<ImageKind, CurrentImage> | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  const [asked, setAsked] = useState(0);

  useEffect(() => {
    let live = true;
    void creatorApi
      .images(creator.id)
      .then((r) => live && (r.ok ? setImages(r.data) : setProblem(failure(r))));
    return () => {
      live = false;
    };
  }, [creator.id, asked]);

  if (problem) return <Alert tone={problem.tone}>{problem.text}</Alert>;
  if (!images) return <p className="text-muted-foreground">Loading your images…</p>;
  return (
    <div className="grid gap-8 md:grid-cols-2">
      {(["profile", "background"] as const).map((kind) => (
        <ImageSlot
          key={kind}
          creator={creator}
          kind={kind}
          current={images[kind]}
          onUploaded={() => setAsked((n) => n + 1)}
        />
      ))}
    </div>
  );
}

/** A profile picture is sent as soon as it is chosen; a background once its framing is. */
function ImageSlot({
  creator,
  kind,
  current,
  onUploaded,
}: {
  creator: CreatorRef;
  kind: ImageKind;
  current: CurrentImage;
  onUploaded: () => void;
}) {
  const input = useId();
  const [outcome, setOutcome] = useState<Outcome>(null);
  const [pending, setPending] = useState(false);
  const busy = useRef(false); // one upload at a time per image: the API refuses a second one anyway (409)
  const [chosen, setChosen] = useState<{ file: File; url: string } | null>(null);
  useEffect(() => () => void (chosen && URL.revokeObjectURL(chosen.url)), [chosen]);
  const rule = IMAGE_RULES[kind];
  const src = current.url && /^https:\/\//i.test(current.url) ? current.url : null;

  function choose(file: File | undefined, field: HTMLInputElement) {
    if (!file || busy.current) return;
    const bad = imageFileProblem(kind, file);
    field.value = ""; // the same file can be chosen again
    setChosen(null);
    setOutcome(bad ? { tone: "error", text: bad } : null);
    if (bad) return;
    if (kind === "background") setChosen({ file, url: URL.createObjectURL(file) });
    else void upload(file);
  }

  async function upload(file: File, crop?: Crop) {
    if (busy.current) return;
    busy.current = true;
    setPending(true);
    setOutcome(null);
    const r = await creatorApi.uploadImage(creator.id, kind, file, ...(crop ? [crop] : []));
    busy.current = false;
    setPending(false);
    if (!r.ok) return setOutcome(failure(r));
    setChosen(null);
    const warning = (r.data as { quality_warning?: boolean }).quality_warning;
    setOutcome({
      tone: "info",
      text: warning ? "Saved. The picture is small, so it may look soft." : "Saved.",
    });
    onUploaded();
  }

  return (
    <section aria-labelledby={`${input}-heading`} className="space-y-3">
      <h2 id={`${input}-heading`} className="text-lg font-semibold">
        {rule.label}
      </h2>
      <div
        className={`overflow-hidden border border-border bg-muted ${kind === "profile" ? "size-32 rounded-full" : "aspect-video w-full rounded-md"}`}
      >
        {src && (
          // eslint-disable-next-line @next/next/no-img-element -- a signed, short-lived URL: next/image would cache it
          <img src={src} alt={`Your ${rule.label.toLowerCase()}`} className="size-full object-cover" />
        )}
      </div>
      <p className="text-sm">
        {current.validated
          ? current.quality_warning
            ? "In use. It is small, so it may look soft."
            : "In use."
          : src
            ? "Upload it again: this copy was not checked."
            : "Not uploaded yet."}
      </p>
      <div className="space-y-1">
        <label htmlFor={input} className="text-sm font-medium">
          {src ? "Replace" : "Upload"} {rule.label.toLowerCase()}
        </label>
        <input
          id={input}
          type="file"
          accept={TYPES.join(",")}
          disabled={pending}
          onChange={(e) => choose(e.target.files?.[0], e.currentTarget)}
          className={FILE_INPUT}
        />
        <p className="text-xs text-muted-foreground">{rule.hint}</p>
      </div>
      {chosen && (
        <Framing
          key={chosen.url}
          url={chosen.url}
          pending={pending}
          onSave={(crop) => void upload(chosen.file, crop)}
          onCancel={() => setChosen(null)}
        />
      )}
      {pending && <p role="status">Uploading…</p>}
      {outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}
    </section>
  );
}
