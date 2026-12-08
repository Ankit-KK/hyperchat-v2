"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useEffect, useMemo, useRef, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import type { Creator, Pricing } from "./creator";
import { donorApi, type UploadKind } from "./donor-api";

/** The upload limits as on main (backend/app/uploads/media.py); the API checks them again, these only guide. */
export const VOICE_TYPE = "audio/webm;codecs=opus";
export const VOICE_MAX_BYTES = 5 * 1024 * 1024;
export const MEDIA_MAX_BYTES = 10 * 1024 * 1024;
export const IMAGE_TYPES = ["image/jpeg", "image/png", "image/webp", "image/gif"];

/** The longest voice message for this amount: the highest tier it reaches, else the lowest (rules.voice_max_seconds). */
export function voiceMaxSeconds(tiers: Pricing["voice_duration_tiers"], amount: number): number | null {
  if (!tiers.length) return null;
  const sorted = [...tiers].sort((a, b) => b.min_amount - a.min_amount);
  return (sorted.find((t) => amount >= t.min_amount) ?? sorted[sorted.length - 1]!).max_duration_seconds;
}

/** The creator's picture limit, capped by the platform's (media_limit_bytes); 0 means pictures are off. */
export function mediaLimitBytes(creator: Creator): number {
  const mb = creator.media_max_file_size_mb;
  return mb == null ? MEDIA_MAX_BYTES : Math.min(MEDIA_MAX_BYTES, Math.floor(mb * 1024 * 1024));
}

export function imageProblem(file: File, limit: number): string | null {
  if (!IMAGE_TYPES.includes(file.type)) return "Choose a JPG, PNG, WebP or GIF picture.";
  if (file.size > limit) return `The picture is too large. The maximum is ${formatMb(limit)}.`;
  if (file.size === 0) return "The picture is empty.";
  return null;
}
const formatMb = (bytes: number) => `${Math.round((bytes / 1024 / 1024) * 10) / 10} MB`;

/**
 * Uploads one file: a fresh single-use grant, then the file as the raw body. Returns the URL the checkout sends. One
 * attempt each, never retried; a refused upload does not use the grant up, but a new try asks for a new one anyway.
 */
export async function uploadAttachment(
  slug: string,
  kind: UploadKind,
  file: Blob,
  type: string,
): Promise<{ ok: true; url: string } | { ok: false; outcome: Outcome }> {
  const grant = await donorApi.uploadGrant(slug, kind);
  if (!grant.ok) return { ok: false, outcome: failure(grant) };
  const done = await donorApi.upload(slug, kind, grant.data.grant, file, type);
  if (!done.ok) return { ok: false, outcome: failure(done) };
  const url = kind === "voice" ? done.data.voice_message_url : done.data.media_url;
  if (!url)
    return {
      ok: false,
      outcome: { tone: "error", text: "The upload could not be completed. Please try again." },
    };
  return { ok: true, url };
}

const NO_MICROPHONE = "The microphone is not available. Allow it in the browser and try again.";
const NO_WEBM =
  "This browser cannot record voice messages in the format HyperChat plays (WebM). Please use a recent Chrome, Edge " +
  "or Firefox, or send a different kind of message.";

export const canRecordVoice = () =>
  typeof window !== "undefined" &&
  typeof window.MediaRecorder !== "undefined" &&
  MediaRecorder.isTypeSupported(VOICE_TYPE) &&
  !!navigator.mediaDevices?.getUserMedia;

/** An object URL for a local file, revoked when it changes or the component goes away. */
function useObjectUrl(file: Blob | null): string | null {
  const url = useMemo(() => (file ? URL.createObjectURL(file) : null), [file]);
  useEffect(() => () => void (url && URL.revokeObjectURL(url)), [url]);
  return url;
}

/**
 * Records one voice message as WebM/Opus (the only type the API takes), stopped at the amount's limit. The donor hears
 * it before paying; nothing leaves the browser until the form is sent.
 */
export function VoiceRecorder({
  maxSeconds,
  value,
  onChange,
}: {
  maxSeconds: number;
  value: Blob | null;
  onChange: (recording: Blob | null) => void;
}) {
  const [elapsed, setElapsed] = useState<number | null>(null); // null: not recording
  const [problem, setProblem] = useState<Outcome>(null);
  const recorder = useRef<MediaRecorder | null>(null);
  // Set before the microphone is asked for and cleared on every way out: one stream and one recorder at a time.
  const busy = useRef(false);
  const live = useRef(true);
  const url = useObjectUrl(value);

  useEffect(() => {
    const alive = live;
    alive.current = true;
    return () => {
      alive.current = false; // a recording still running when the picker goes away is dropped, never sent
      const r = recorder.current;
      if (r && r.state !== "inactive") r.stop();
    };
  }, []);

  async function start() {
    if (busy.current) return; // a second click while the permission prompt is open
    busy.current = true;
    setProblem(null);
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch {
      busy.current = false;
      return setProblem({ tone: "error", text: NO_MICROPHONE });
    }
    const release = () => stream.getTracks().forEach((t) => t.stop());
    if (!live.current) {
      busy.current = false;
      return release();
    }
    const fail = (text: string, tone: "info" | "error") => {
      release();
      recorder.current = null;
      busy.current = false;
      onChange(null);
      setElapsed(null);
      setProblem({ tone, text });
    };
    let r: MediaRecorder;
    try {
      r = new MediaRecorder(stream, { mimeType: VOICE_TYPE });
    } catch {
      return fail(NO_WEBM, "info"); // a browser that claims WebM but refuses it: never record a type the API refuses
    }
    if (r.mimeType && !r.mimeType.startsWith("audio/webm")) return fail(NO_WEBM, "info");
    const chunks: Blob[] = [];
    let seconds = 0;
    const clock: { id?: ReturnType<typeof setInterval> } = {}; // set once recording has started
    r.ondataavailable = (e) => e.data.size && chunks.push(e.data);
    r.onstop = () => {
      clearInterval(clock.id);
      release();
      if (recorder.current === r) recorder.current = null;
      busy.current = false;
      if (!live.current) return;
      setElapsed(null);
      // The API takes WebM only: a recorder that produced anything else is refused here, not by a failed upload.
      if (chunks.some((c) => c.type && !c.type.startsWith("audio/webm"))) return fail(NO_WEBM, "info");
      const recording = new Blob(chunks, { type: "audio/webm" });
      if (recording.size > VOICE_MAX_BYTES) {
        return fail("The recording is too large. Please record a shorter message.", "error");
      }
      onChange(recording.size ? recording : null);
    };
    try {
      r.start(1000);
    } catch {
      return fail(NO_MICROPHONE, "error");
    }
    recorder.current = r;
    clock.id = setInterval(() => {
      seconds += 1;
      setElapsed(seconds);
      if (seconds >= maxSeconds && r.state === "recording") r.stop(); // the API allows a 2 s overshoot, no more
    }, 1000);
    onChange(null);
    setElapsed(0);
  }

  if (!canRecordVoice()) return <Alert tone="info">{NO_WEBM}</Alert>;
  return (
    <div className="space-y-2">
      <p className="text-sm text-muted-foreground">Up to {maxSeconds} seconds for this amount.</p>
      {elapsed !== null ? (
        <div className="flex items-center gap-3">
          <span role="status" className="text-sm">
            Recording… {elapsed} s
          </span>
          <Button type="button" variant="secondary" size="sm" onClick={() => recorder.current?.stop()}>
            Stop recording
          </Button>
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-3">
          {url && (
            // eslint-disable-next-line jsx-a11y/media-has-caption -- the donor's own recording, just made: no transcript exists
            <audio controls src={url} aria-label="Your voice message" className="h-10" />
          )}
          <Button type="button" variant="secondary" size="sm" onClick={() => void start()}>
            {value ? "Record again" : "Record a voice message"}
          </Button>
        </div>
      )}
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
    </div>
  );
}

/** Picks one picture, checked here for type and size (the API checks the content again) and shown before paying. */
export function ImagePicker({
  limitBytes,
  value,
  onChange,
}: {
  limitBytes: number;
  value: File | null;
  onChange: (file: File | null) => void;
}) {
  const [problem, setProblem] = useState<string | null>(null);
  const url = useObjectUrl(value);
  return (
    <div className="space-y-2">
      <label className="block space-y-1 text-sm">
        <span className="font-medium">Picture</span>
        <input
          type="file"
          accept={IMAGE_TYPES.join(",")}
          onChange={(e) => {
            const file = e.target.files?.[0] ?? null;
            const bad = file && imageProblem(file, limitBytes);
            setProblem(bad || null);
            onChange(file && !bad ? file : null);
          }}
          className="block w-full text-sm"
        />
      </label>
      <p className="text-xs text-muted-foreground">JPG, PNG, WebP or GIF, up to {formatMb(limitBytes)}.</p>
      {url && (
        // eslint-disable-next-line @next/next/no-img-element -- a local object URL: next/image cannot load it
        <img
          src={url}
          alt="Preview of what you will send"
          className="max-h-48 rounded-md border border-border object-contain"
        />
      )}
      {problem && <Alert tone="error">{problem}</Alert>}
    </div>
  );
}
