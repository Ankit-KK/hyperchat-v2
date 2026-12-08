"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useEffect, useId, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { creatorApi, type CreatorRef, type Settings, type SettingsPatch } from "./creator-api";
import { TierEditor } from "./tiers";

/**
 * The creator's settings (D-M1). The form keeps only what the creator edits; Save sends the fields whose value differs
 * from what the API last answered, never the rest. So an older value the API's current rules would refuse (a minimum
 * below today's floor) is never sent again and never blocks saving another field. The API checks every value and
 * answers with the stored settings; its refusal is shown as it words it. Limits below are UX only.
 */
type Key = keyof SettingsPatch & keyof Settings;
type Field =
  | { key: Key; label: string; kind: "bool"; hint?: string }
  | {
      key: Key;
      label: string;
      kind: "number";
      min?: number;
      max?: number;
      step?: number | "any";
      empty?: string;
    }
  | { key: Key; label: string; kind: "text"; maxLength?: number; nullable?: boolean; hint?: string }
  | { key: Key; label: string; kind: "select"; options: [string, string][] }
  | { key: Key; label: string; kind: "color" };

const TTS_LANGUAGES = [
  "Hindi",
  "English",
  "Arabic",
  "Chinese",
  "French",
  "German",
  "Indonesian",
  "Italian",
  "Japanese",
  "Korean",
  "Portuguese",
  "Russian",
  "Spanish",
  "Thai",
  "Turkish",
  "Vietnamese",
]; // backend/app/dashboard/validation.py TTS_LANGUAGES

export const GROUPS: { title: string; fields: Field[] }[] = [
  {
    title: "What viewers can send",
    fields: [
      { key: "tts_enabled", label: "Read messages aloud (text-to-speech)", kind: "bool" },
      {
        key: "tts_language_boost",
        label: "Text-to-speech language",
        kind: "select",
        options: TTS_LANGUAGES.map((l) => [l, l]),
      },
      {
        key: "el_voice_id",
        label: "Text-to-speech voice ID",
        kind: "text",
        maxLength: 64,
        nullable: true,
        hint: "Leave empty for the default voice.",
      },
      { key: "media_upload_enabled", label: "Pictures and GIFs", kind: "bool" },
      { key: "hypersound_enabled", label: "HyperSounds", kind: "bool" },
      { key: "ai_sfx_enabled", label: "AI sound effects", kind: "bool" },
      { key: "ai_music_enabled", label: "AI music", kind: "bool" },
      { key: "ai_sfx_seconds", label: "AI sound effect length (seconds)", kind: "number", min: 3, max: 10 },
      { key: "ai_music_seconds", label: "AI music length (seconds)", kind: "number", min: 5, max: 30 },
    ],
  },
  {
    title: "Minimum amounts (INR)",
    fields: [
      {
        key: "message_min_amount",
        label: "Text message",
        kind: "number",
        step: "any",
        empty: "Platform minimum",
      },
      {
        key: "voice_min_amount",
        label: "Voice message",
        kind: "number",
        step: "any",
        empty: "Platform minimum",
      },
      {
        key: "media_min_amount",
        label: "Picture or GIF",
        kind: "number",
        step: "any",
        empty: "Platform minimum",
      },
      {
        key: "ai_sfx_min_amount",
        label: "AI sound effect",
        kind: "number",
        step: "any",
        empty: "Platform minimum",
      },
      {
        key: "ai_music_min_amount",
        label: "AI music",
        kind: "number",
        step: "any",
        empty: "Platform minimum",
      },
    ],
  },
  {
    title: "Moderation",
    fields: [
      { key: "text_approval_required", label: "Approve text messages before they play", kind: "bool" },
      { key: "voice_approval_required", label: "Approve voice messages before they play", kind: "bool" },
      { key: "media_approval_required", label: "Approve pictures and GIFs before they show", kind: "bool" },
      { key: "telegram_moderation_enabled", label: "Moderate from Telegram", kind: "bool" },
      { key: "discord_moderation_enabled", label: "Moderate from Discord", kind: "bool" },
    ],
  },
  {
    title: "Overlay",
    fields: [
      {
        key: "alert_box_scale",
        label: "Alert size",
        kind: "select",
        options: [
          ["0.75", "Small"],
          ["1", "Normal"],
          ["1.25", "Large"],
          ["1.5", "Extra large"],
        ],
      },
      { key: "alert_overlay_id", label: "Alert style", kind: "number", min: 0, max: 16 },
      { key: "leaderboard_overlay_id", label: "Leaderboard style", kind: "number", min: 0, max: 15 },
      { key: "goal_overlay_id", label: "Goal style", kind: "number", min: 0, max: 6 },
      { key: "overlay_adjust_mode", label: "Show positioning guides in OBS", kind: "bool" },
      { key: "leaderboard_widget_enabled", label: "Leaderboard widget", kind: "bool" },
      { key: "leaderboard_bg_enabled", label: "Leaderboard background", kind: "bool" },
    ],
  },
  {
    title: "Goal",
    fields: [
      {
        key: "goal_is_active",
        label: "Show a goal",
        kind: "bool",
        // dashboard/repository.py update_settings: turning it on stamps a new start (D-G); progress counts from there
        hint: "Turning the goal on starts its progress from that moment. Turning it off and on again starts over.",
      },
      { key: "goal_name", label: "Goal name", kind: "text", maxLength: 120 },
      { key: "goal_target_amount", label: "Goal target (INR)", kind: "number", step: "any" },
    ],
  },
  {
    title: "Page",
    fields: [{ key: "brand_color", label: "Accent colour", kind: "color" }],
  },
];

type Draft = Partial<Record<Key, string | boolean>>;

/** The form's text for a stored value (numbers as typed text, null as empty). */
const shown = (value: unknown): string | boolean =>
  typeof value === "boolean" ? value : value === null || value === undefined ? "" : String(value);

/**
 * The changes to send: each edited field whose value differs from the stored one, converted back to the API's type.
 * Only el_voice_id can be cleared (to null): emptying any other stored value is a problem to show, never a silent
 * "no change", because the API cannot set those back and the stored value would stay in force.
 */
export function changesFrom(
  draft: Draft,
  base: Settings,
): { changes: SettingsPatch; problem: string | null } {
  const changes: Record<string, unknown> = {};
  for (const group of GROUPS) {
    for (const field of group.fields) {
      if (!(field.key in draft)) continue;
      const value = draft[field.key]!;
      if (value === shown(base[field.key])) continue; // back to the stored value: nothing to send
      if (value === "" && !(field.kind === "text" && field.nullable)) {
        return {
          changes: {},
          problem: `${field.label} cannot be empty. Enter ${field.kind === "number" ? "an amount" : "a value"} or undo the change.`,
        };
      }
      if (field.kind === "bool") changes[field.key] = value;
      else if (field.kind === "number" || (field.kind === "select" && field.key === "alert_box_scale")) {
        const n = Number(value);
        if (!Number.isFinite(n)) return { changes: {}, problem: `${field.label} must be a number.` };
        changes[field.key] = n;
      } else if (field.kind === "text" && field.nullable && value === "") changes[field.key] = null;
      else changes[field.key] = value;
    }
  }
  return { changes: changes as SettingsPatch, problem: null };
}

export function SettingsView({ creator }: { creator: CreatorRef }) {
  const [base, setBase] = useState<Settings | null>(null);
  const [draft, setDraft] = useState<Draft>({});
  const [outcome, setOutcome] = useState<Outcome>(null);
  const [pending, setPending] = useState(false);
  const formId = useId();

  useEffect(() => {
    let live = true;
    void creatorApi
      .settings(creator.id)
      .then((r) => live && (r.ok ? setBase(r.data) : setOutcome(failure(r))));
    return () => {
      live = false;
    };
  }, [creator.id]);

  if (!base)
    return outcome ? <Alert tone={outcome.tone}>{outcome.text}</Alert> : <p>Loading your settings…</p>;
  const { changes, problem } = changesFrom(draft, base);
  const count = Object.keys(changes).length;
  const edited = Object.keys(draft).length > 0;

  async function save(event: React.FormEvent) {
    event.preventDefault();
    if (pending || !base) return;
    if (problem) return; // already shown under the form; nothing is sent
    if (!count) return setOutcome({ tone: "info", text: "Nothing to save." });
    setPending(true);
    setOutcome(null);
    const r = await creatorApi.saveSettings(creator.id, changes);
    setPending(false);
    if (!r.ok) return setOutcome(failure(r)); // the edits stay, so the creator can correct and save again
    setBase(r.data.settings);
    setDraft({}); // the fields were disabled while saving: no edit is lost here
    setOutcome({ tone: "info", text: "Saved." });
  }

  const value = (key: Key) => (key in draft ? draft[key]! : shown(base[key]));
  const edit = (key: Key, next: string | boolean) => setDraft((d) => ({ ...d, [key]: next }));

  return (
    <div className="space-y-10">
      <DisplayName
        creator={creator}
        current={base.name}
        onRenamed={(name) => setBase((b) => b && { ...b, name })}
      />
      {/* noValidate: the API is the authority; a browser rule must never block a save over an untouched old value. */}
      <form method="post" id={formId} noValidate onSubmit={(e) => void save(e)} className="space-y-8">
        {GROUPS.map((group) => (
          <fieldset key={group.title} disabled={pending} className="space-y-3">
            <legend className="text-lg font-semibold">{group.title}</legend>
            {group.fields.map((field) => (
              <FieldRow
                key={field.key}
                field={field}
                value={value(field.key)}
                storedEmpty={shown(base[field.key]) === ""}
                onChange={edit}
              />
            ))}
          </fieldset>
        ))}
        <div className="sticky bottom-0 flex flex-wrap items-center gap-3 border-t border-border bg-background py-3">
          <Button type="submit" disabled={pending || (count === 0 && !problem)} aria-busy={pending}>
            {pending ? "Saving…" : count ? `Save ${count} change${count === 1 ? "" : "s"}` : "No changes"}
          </Button>
          {edited && (
            <Button
              type="button"
              variant="secondary"
              disabled={pending}
              onClick={() => {
                setDraft({});
                setOutcome(null);
              }}
            >
              Undo changes
            </Button>
          )}
          <div aria-live="polite" className="min-w-0 flex-1">
            {problem ? (
              <Alert tone="error">{problem}</Alert>
            ) : (
              outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>
            )}
          </div>
        </div>
      </form>
      {(["message_char_tiers", "voice_tiers"] as const).map((kind) => (
        <TierEditor key={kind} creator={creator} kind={kind} stored={base[kind]} onSaved={setBase} />
      ))}
    </div>
  );
}

function FieldRow({
  field,
  value,
  storedEmpty,
  onChange,
}: {
  field: Field;
  value: string | boolean;
  storedEmpty: boolean;
  onChange: (key: Key, value: string | boolean) => void;
}) {
  const id = useId();
  if (field.kind === "bool") {
    return (
      <div>
        <label htmlFor={id} className="flex items-center gap-2 text-sm">
          <input
            id={id}
            type="checkbox"
            checked={value === true}
            aria-describedby={field.hint ? `${id}-hint` : undefined}
            onChange={(e) => onChange(field.key, e.target.checked)}
          />
          {field.label}
        </label>
        {field.hint && (
          <p id={`${id}-hint`} className="ml-6 text-xs text-muted-foreground">
            {field.hint}
          </p>
        )}
      </div>
    );
  }
  const input = "h-10 w-full max-w-xs rounded-md border border-border bg-background px-3";
  return (
    <div className="flex flex-col gap-1">
      <label htmlFor={id} className="text-sm font-medium">
        {field.label}
      </label>
      {field.kind === "select" ? (
        <select
          id={id}
          value={String(value)}
          onChange={(e) => onChange(field.key, e.target.value)}
          className={input}
        >
          {value === "" && <option value="">Not set</option>}
          {/* a stored value the list does not name (an older spelling): shown as it is, never replaced silently */}
          {value !== "" && !field.options.some(([v]) => v === value) && (
            <option value={String(value)}>{String(value)}</option>
          )}
          {field.options.map(([v, label]) => (
            <option key={v} value={v}>
              {label}
            </option>
          ))}
        </select>
      ) : field.kind === "color" ? (
        <div className="flex items-center gap-2">
          <input
            id={id}
            type="color"
            value={/^#[0-9a-f]{6}$/i.test(String(value)) ? String(value) : "#c8743a"}
            onChange={(e) => onChange(field.key, e.target.value)}
            className="h-10 w-14 rounded-md border border-border bg-background"
          />
          <span className="text-sm text-muted-foreground">{String(value) || "Not set"}</span>
        </div>
      ) : (
        <input
          id={id}
          type={field.kind === "number" ? "number" : "text"}
          inputMode={field.kind === "number" ? "decimal" : undefined}
          value={String(value)}
          min={field.kind === "number" ? field.min : undefined}
          max={field.kind === "number" ? field.max : undefined}
          step={field.kind === "number" ? (field.step ?? 1) : undefined}
          maxLength={field.kind === "text" ? field.maxLength : undefined}
          placeholder={field.kind === "number" && storedEmpty ? field.empty : undefined}
          onChange={(e) => onChange(field.key, e.target.value)}
          className={input}
        />
      )}
      {field.kind === "text" && field.hint && <p className="text-xs text-muted-foreground">{field.hint}</p>}
    </div>
  );
}

/** PUT .../name: its own write (a limited number of changes in 30 days, which the API counts and reports). */
function DisplayName({
  creator,
  current,
  onRenamed,
}: {
  creator: CreatorRef;
  current: string;
  onRenamed: (name: string) => void;
}) {
  const id = useId();
  const [name, setName] = useState(current);
  const [outcome, setOutcome] = useState<Outcome>(null);
  const [pending, setPending] = useState(false);

  async function rename(event: React.FormEvent) {
    event.preventDefault();
    const next = name.trim();
    if (pending || !next || next === current) return;
    setPending(true);
    setOutcome(null);
    const r = await creatorApi.rename(creator.id, next);
    setPending(false);
    if (!r.ok) return setOutcome(failure(r));
    onRenamed(r.data.name);
    setOutcome({
      tone: "info",
      text:
        r.data.result === "unchanged"
          ? "That is already your display name."
          : `Saved. ${r.data.changes_remaining} more change${r.data.changes_remaining === 1 ? "" : "s"} allowed in the next 30 days.`,
    });
  }

  return (
    <form method="post" onSubmit={(e) => void rename(e)} className="space-y-2">
      <label htmlFor={id} className="text-lg font-semibold">
        Display name
      </label>
      <div className="flex flex-wrap gap-2">
        <input
          id={id}
          value={name}
          maxLength={100}
          onChange={(e) => setName(e.target.value)}
          className="h-10 w-full max-w-xs rounded-md border border-border bg-background px-3"
        />
        <Button
          type="submit"
          variant="secondary"
          disabled={pending || !name.trim() || name.trim() === current}
        >
          {pending ? "Saving…" : "Change name"}
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">
        Shown on your page and in alerts. It can be changed a few times a month.
      </p>
      <div aria-live="polite">{outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}</div>
    </form>
  );
}
