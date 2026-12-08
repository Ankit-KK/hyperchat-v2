"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useEffect, useMemo, useRef, useState } from "react";
import { FILE_INPUT, failure, type Outcome } from "../../../components/forms";
import type { Pricing } from "./creator";
import { donorApi, type UploadKind } from "./donor-api";
import { MEDIA_MAX_BYTES, mediaLimitBytes } from "./kinds";

export { MEDIA_MAX_BYTES, mediaLimitBytes };

/** The upload limits as on main (backend/app/uploads/media.py); the API checks them again, these only guide. */
export const VOICE_TYPE = "audio/webm;codecs=opus";
export const VOICE_MAX_BYTES = 5 * 1024 * 1024;
export const IMAGE_TYPES = ["image/jpeg", "image/png", "image/webp", "image/gif"];

/** The longest voice message for this amount: the highest tier it reaches, else the lowest (rules.voice_max_seconds). */
export function voiceMaxSeconds(tiers: Pricing["voice_duration_tiers"], amount: number): number | null {
  if (!tiers.length) return null;
  const sorted = [...tiers].sort((a, b) => b.min_amount - a.min_amount);
  return (sorted.find((t) => amount >= t.min_amount) ?? sorted[sorted.length - 1]!).max_duration_seconds;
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

/** 7 -> "0:07". */
export const clock = (seconds: number) =>
  `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;

/** An object URL for a local file, revoked when it changes or the component goes away. */
export function useObjectUrl(file: Blob | null): string | null {
  const url = useMemo(() => (file ? URL.createObjectURL(file) : null), [file]);
  useEffect(() => () => void (url && URL.revokeObjectURL(url)), [url]);
  return url;
}

/** Plays a local recording on request (the phone summary row): toggle plays or stops; stops when it goes away. */
export function usePlayback(url: string | null): { on: boolean; toggle: () => void; stop: () => void } {
  const [on, setOn] = useState(false);
  const player = useRef<HTMLAudioElement | null>(null);
  // Every stop, new recording and unmount moves this on: a play() that resolves later then does nothing.
  const turn = useRef(0);
  // A new or removed recording (or another tab): whatever was playing stops, and the button says Play again.
  const [heard, setHeard] = useState(url);
  if (heard !== url) {
    setHeard(url);
    setOn(false);
  }
  useEffect(() => {
    const plays = turn;
    return () => {
      plays.current++;
      player.current?.pause();
    };
  }, [url]);
  function stop() {
    turn.current++;
    player.current?.pause();
    setOn(false);
  }
  function toggle() {
    if (!url) return;
    if (on) return stop();
    const mine = ++turn.current;
    const audio = (player.current ??= new Audio());
    audio.src = url;
    audio.onended = () => mine === turn.current && setOn(false);
    void audio.play().then(
      () => mine === turn.current && setOn(true),
      () => mine === turn.current && setOn(false),
    );
  }
  return { on, toggle, stop };
}

/**
 * Records one voice message as WebM/Opus (the only type the API takes), stopped at the amount's limit. The donor hears
 * it before paying; nothing leaves the browser until the form is sent.
 */
export function VoiceRecorder({
  maxSeconds,
  recordedSeconds,
  value,
  onChange,
  onInterrupted,
}: {
  maxSeconds: number;
  /** The kept recording's length, held by the form (so it survives this recorder unmounting). */
  recordedSeconds: number;
  value: Blob | null;
  /** The recording and its length in whole seconds (for the review), or null. */
  onChange: (recording: Blob | null, seconds?: number) => void;
  /** Told when the recorder goes away mid-recording (a sheet closed, the screen rotated): that recording is not kept. */
  onInterrupted?: () => void;
}) {
  const [elapsed, setElapsed] = useState<number | null>(null); // null: not recording
  const [problem, setProblem] = useState<Outcome>(null);
  const recorder = useRef<MediaRecorder | null>(null);
  // Set before the microphone is asked for and cleared on every way out: one stream and one recorder at a time.
  const busy = useRef(false);
  const live = useRef(true);
  const url = useObjectUrl(value);
  const interrupted = useRef(onInterrupted);
  useEffect(() => {
    interrupted.current = onInterrupted;
  });

  useEffect(() => {
    const alive = live;
    alive.current = true;
    return () => {
      alive.current = false; // a recording still running when the picker goes away is dropped, never sent
      const r = recorder.current;
      if (r && r.state !== "inactive") {
        r.stop();
        interrupted.current?.(); // never silently: the form says the recording stopped and was not kept
      }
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
      onChange(recording.size ? recording : null, recording.size ? seconds : undefined);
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
  // Layout from the website's donation prototype (components/VoiceRecorder.tsx at 57a072f119): a large timer and
  // sound bars while recording, then listen, record again or delete. The bars are decorative (CSS, not the
  // microphone's level) and stop under reduced motion; recording, its type and its limit are V2's, unchanged.
  return (
    <div className="space-y-3 rounded-[10px] border border-border/70 p-4">
      <p className="text-sm text-muted-foreground">Up to {maxSeconds} seconds for this amount.</p>
      {elapsed !== null ? (
        <div className="flex flex-wrap items-center gap-4">
          <span aria-hidden="true" className="hc-voice-bars">
            {[0, 1, 2, 3, 4].map((i) => (
              <span key={i} />
            ))}
          </span>
          {/* Only "Recording…" is announced; the ticking time is not (it would be read every second). */}
          <span className="flex flex-col">
            <span role="status" className="text-sm text-muted-foreground">
              Recording…
            </span>
            <span className="text-3xl tabular-nums">
              {clock(elapsed)} <span className="text-base text-muted-foreground">/ {clock(maxSeconds)}</span>
            </span>
          </span>
          <Button type="button" variant="secondary" size="sm" onClick={() => recorder.current?.stop()}>
            Stop recording
          </Button>
        </div>
      ) : (
        <div className="space-y-3">
          {url && (
            <>
              {/* Announced once, when the recording ends. */}
              <p role="status" className="text-sm">
                Your recording: {clock(recordedSeconds)}
              </p>
              {/* eslint-disable-next-line jsx-a11y/media-has-caption -- the donor's own recording, just made: no transcript exists */}
              <audio controls src={url} aria-label="Your voice message" className="h-10 w-full" />
            </>
          )}
          <div className="flex flex-wrap gap-2">
            <Button type="button" variant="secondary" size="sm" onClick={() => void start()}>
              {value ? "Record again" : "Record a voice message"}
            </Button>
            {value && (
              <Button type="button" variant="ghost" size="sm" onClick={() => onChange(null)}>
                Delete the recording
              </Button>
            )}
          </div>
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
  const [over, setOver] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const url = useObjectUrl(value);
  // The same check for a chosen and a dropped file: type and size here, the content again at the API.
  // `dropped`: the native field still shows its last choice, so it is cleared (its name comes from state below);
  // a refused file clears it too, so the same file can be chosen again.
  const take = (file: File | null, dropped = false) => {
    const bad = file && imageProblem(file, limitBytes);
    if ((dropped || bad) && input.current) input.current.value = "";
    setProblem(bad || null);
    onChange(file && !bad ? file : null);
  };
  // Layout from the website's donation prototype (components/MediaPicker.tsx at 57a072f119): a drop area with the
  // preview, replace and remove. The normal file button stays inside it; the size limit is the creator's.
  return (
    <div className="space-y-2">
      <div
        onDragOver={(e) => {
          e.preventDefault();
          setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setOver(false);
          take(e.dataTransfer.files?.[0] ?? null, true);
        }}
        className={`space-y-3 rounded-[10px] border border-dashed p-4 ${over ? "border-primary bg-muted" : "border-border"}`}
      >
        {url && (
          // eslint-disable-next-line @next/next/no-img-element -- a local object URL: next/image cannot load it
          <img
            src={url}
            alt="Preview of what you will send"
            className="max-h-48 rounded-md border border-border object-contain"
          />
        )}
        <label className="block space-y-1 text-sm">
          <span className="font-medium">{value ? "Replace the picture" : "Picture"}</span>
          <input
            ref={input}
            type="file"
            accept={IMAGE_TYPES.join(",")}
            onChange={(e) => take(e.target.files?.[0] ?? null)}
            className={FILE_INPUT}
          />
        </label>
        {value && <p className="text-sm break-words">Chosen: {value.name}</p>}
        <p className="text-xs text-muted-foreground">
          {/* Only where a file can be dragged (a fine pointer): "drop" means nothing on a phone. */}
          <span className="hc-fine-pointer">Or drop it here. </span>
          JPG, PNG, WebP or GIF, up to {formatMb(limitBytes)}.
        </p>
        {value && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => {
              if (input.current) input.current.value = "";
              take(null);
            }}
          >
            Remove the picture
          </Button>
        )}
      </div>
      {problem && <Alert tone="error">{problem}</Alert>}
    </div>
  );
}
