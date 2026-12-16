"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useId, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { creatorApi, type CreatorRef, type Settings } from "./creator-api";

/**
 * PAY-14 tiers: how long a message or a voice message may be for a given amount (whole INR). Each list is its own
 * save: the PATCH carries only that list, and replaces it whole. The checks below repeat backend/app/dashboard/
 * validation.py (TIERS_MAX, CHAR_TIER_RANGE, VOICE_TIER_SECONDS, PRICING_MAX_INR, strictly increasing) as UX only;
 * the API is the authority and its refusal is shown as it words it. What an empty list or an amount below the lowest
 * tier means is payments/rules.py (message_char_limit, voice_max_seconds, and sanitize cutting every message to MESSAGE_MAX).
 */
export type TierKind = "message_char_tiers" | "voice_tiers";
const MAX_TIERS = 5;
const MAX_AMOUNT = 10_000;
export const TIER_SPEC = {
  message_char_tiers: {
    title: "Message length by amount",
    size: "max_chars",
    unit: "characters",
    range: [50, 500],
    empty: "No tiers: a message of any amount can be up to HyperChat's standard 500 characters.",
    below: "A message below your lowest tier can be up to HyperChat's standard 500 characters.",
  },
  voice_tiers: {
    title: "Voice message length by amount",
    size: "max_duration_seconds",
    unit: "seconds",
    range: [5, 30],
    empty: "No tiers of your own: HyperChat's standard voice message lengths apply.",
    below: "A voice message below your lowest tier can be as long as the lowest tier allows.",
  },
} as const;

type Row = { amount: string; size: string };
const whole = (v: unknown): v is number => typeof v === "number" && Number.isInteger(v);

/** The stored tiers as rows, lowest amount first (as checkout reads them), and whether any stored entry was skipped. */
export function rowsFrom(kind: TierKind, raw: unknown): { rows: Row[]; skipped: boolean } {
  const size = TIER_SPEC[kind].size;
  const list = Array.isArray(raw) ? raw : [];
  const tiers = list
    .filter((t): t is Record<string, number> => !!t && whole(t.min_amount) && whole(t[size]))
    .sort((a, b) => a.min_amount! - b.min_amount!);
  return {
    rows: tiers.map((t) => ({ amount: String(t.min_amount), size: String(t[size]) })),
    skipped: (raw != null && !Array.isArray(raw)) || tiers.length !== list.length,
  };
}

/** The first problem with the rows, or null. */
export function tierProblem(kind: TierKind, rows: Row[]): string | null {
  const { range, unit } = TIER_SPEC[kind];
  if (rows.length > MAX_TIERS) return `At most ${MAX_TIERS} tiers.`;
  const parsed = rows.map((r) => ({ amount: Number(r.amount), size: Number(r.size) }));
  for (const [i, r] of parsed.entries()) {
    if (rows[i]!.amount.trim() === "" || !Number.isInteger(r.amount) || r.amount < 0 || r.amount > MAX_AMOUNT)
      return `Tier ${i + 1}: the amount must be a whole number of rupees from 0 to ${MAX_AMOUNT}.`;
    if (rows[i]!.size.trim() === "" || !Number.isInteger(r.size) || r.size < range[0] || r.size > range[1])
      return `Tier ${i + 1}: the length must be a whole number from ${range[0]} to ${range[1]} ${unit}.`;
    const prev = parsed[i - 1];
    if (prev && (r.amount <= prev.amount || r.size <= prev.size))
      return `Tier ${i + 1} must have a higher amount and a longer length than tier ${i}.`;
  }
  return null;
}

export function TierEditor({
  creator,
  kind,
  stored,
  onSaved,
}: {
  creator: CreatorRef;
  kind: TierKind;
  stored: unknown;
  onSaved: (settings: Settings) => void;
}) {
  const spec = TIER_SPEC[kind];
  const id = useId();
  const initial = rowsFrom(kind, stored);
  const [draft, setDraft] = useState<Row[] | null>(null);
  const [tried, setTried] = useState(false);
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);
  const rows = draft ?? initial.rows;
  // stored entries in an older form are replaced by any save, even of the same rows
  const changed =
    initial.skipped || (draft !== null && JSON.stringify(draft) !== JSON.stringify(initial.rows));
  const problem = tierProblem(kind, rows);

  const set = (next: Row[]) => {
    setDraft(next);
    setOutcome(null);
  };
  const edit = (i: number, part: keyof Row, value: string) =>
    set(rows.map((r, j) => (j === i ? { ...r, [part]: value } : r)));

  async function save(event: React.FormEvent) {
    event.preventDefault();
    setTried(true);
    if (pending || !changed || problem) return;
    setPending(true);
    setOutcome(null);
    const tiers = rows.map((r) => ({ min_amount: Number(r.amount), [spec.size]: Number(r.size) }));
    const r = await creatorApi.saveSettings(creator.id, { [kind]: tiers });
    setPending(false);
    if (!r.ok) return setOutcome(failure(r)); // the rows stay, so they can be corrected and saved again
    onSaved(r.data.settings);
    setDraft(null);
    setTried(false);
    setOutcome({ tone: "info", text: "Saved." });
  }

  return (
    <form
      method="post"
      noValidate
      onSubmit={(e) => void save(e)}
      aria-labelledby={`${id}-title`}
      className="space-y-3"
    >
      <h2 id={`${id}-title`} className="text-lg font-semibold">
        {spec.title}
      </h2>
      <p className="text-sm text-muted-foreground">
        From each amount (INR) up, a {kind === "voice_tiers" ? "voice message" : "message"} can be this many{" "}
        {spec.unit}. {rows.length ? spec.below : spec.empty}
      </p>
      {initial.skipped && (
        <Alert tone="info">
          Some saved tiers are in an older form and are not shown here. Saving this list replaces all of them.
        </Alert>
      )}
      <fieldset disabled={pending} className="space-y-2">
        <legend className="sr-only">{spec.title}</legend>
        {rows.map((row, i) => (
          <div key={i} className="flex flex-wrap items-end gap-2">
            <label className="flex flex-col gap-1 text-sm">
              Tier {i + 1} from (INR)
              <input
                type="number"
                inputMode="numeric"
                step={1}
                value={row.amount}
                onChange={(e) => edit(i, "amount", e.target.value)}
                className="h-10 w-28 rounded-md border border-border bg-background px-3"
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              Tier {i + 1} {spec.unit}
              <input
                type="number"
                inputMode="numeric"
                step={1}
                value={row.size}
                onChange={(e) => edit(i, "size", e.target.value)}
                className="h-10 w-28 rounded-md border border-border bg-background px-3"
              />
            </label>
            <Button
              type="button"
              size="sm"
              variant="secondary"
              aria-label={`Remove tier ${i + 1}`}
              onClick={() => set(rows.filter((_, j) => j !== i))}
            >
              Remove
            </Button>
          </div>
        ))}
        <div className="flex flex-wrap gap-2">
          <Button
            type="button"
            size="sm"
            variant="secondary"
            disabled={rows.length >= MAX_TIERS}
            onClick={() => set([...rows, { amount: "", size: "" }])}
          >
            Add a tier
          </Button>
          <Button type="submit" size="sm" disabled={!changed} aria-busy={pending}>
            {pending ? "Saving…" : "Save tiers"}
          </Button>
          {draft !== null && (
            <Button
              type="button"
              size="sm"
              variant="secondary"
              onClick={() => {
                setDraft(null);
                setTried(false);
              }}
            >
              Undo
            </Button>
          )}
        </div>
      </fieldset>
      <div aria-live="polite">
        {tried && problem ? (
          <Alert tone="error">{problem}</Alert>
        ) : (
          outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>
        )}
      </div>
    </form>
  );
}
