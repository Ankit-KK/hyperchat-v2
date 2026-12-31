"use client";

import { Button, Input, Label } from "@hyperchat/ui";
import { useId, useState, type Dispatch, type SetStateAction } from "react";
import { fileSha256 } from "../lib/settlements";
import { DOCUMENT_KINDS, indianSeconds, type DocumentKind, type EvidenceDocument } from "../lib/transfers";

/** The bank evidence: the files stay with the owner; only fingerprint, kind and name are sent. */
export function DocumentFields({
  documents,
  onChange,
}: {
  documents: EvidenceDocument[];
  onChange: Dispatch<SetStateAction<EvidenceDocument[]>>;
}) {
  const id = useId();
  const [problem, setProblem] = useState<string | null>(null);
  async function add(files: File[]) {
    const read: EvidenceDocument[] = [];
    let refused: string | null = null;
    for (const file of files) {
      if (file.name.length > 255 || /[\p{Cc}/\\]/u.test(file.name))
        refused = "A file name is not usable (up to 255 characters, no slashes).";
      else read.push({ kind: "bank_receipt", sha256: await fileSha256(file), name: file.name });
    }
    setProblem(refused);
    // from the current list: it may have changed while the files were read
    onChange((current) =>
      read.reduce(
        (all, d) => (all.some((x) => x.sha256 === d.sha256) ? all : [...all, d]), // the API refuses a copy
        current,
      ),
    );
  }
  return (
    <div className="w-full space-y-1">
      <Label htmlFor={id}>Evidence files</Label>
      <Input
        id={id}
        type="file"
        multiple
        onChange={(e) => {
          const files = [...(e.target.files ?? [])];
          e.target.value = "";
          void add(files);
        }}
      />
      <p className="text-xs text-muted-foreground">
        Keep the file. Only its fingerprint and name are stored. The file name is stored. Leave out names of
        people and account numbers.
      </p>
      <ul className="space-y-1">
        {documents.map((d, n) => (
          <li key={d.sha256} className="flex flex-wrap items-center gap-2">
            <span className="break-all">{d.name}</span>
            <select
              aria-label={`Kind of ${d.name}`}
              value={d.kind}
              onChange={(e) =>
                onChange(
                  documents.map((x, m) => (m === n ? { ...x, kind: e.target.value as DocumentKind } : x)),
                )
              }
              className="h-8 rounded-md border border-border bg-background px-2"
            >
              {DOCUMENT_KINDS.map(([v, l]) => (
                <option key={v} value={v}>
                  {l}
                </option>
              ))}
            </select>
            <Button
              size="sm"
              variant="secondary"
              aria-label={`Remove ${d.name}`}
              onClick={() => onChange(documents.filter((_, m) => m !== n))}
            >
              Remove
            </Button>
          </li>
        ))}
      </ul>
      {documents.length > 20 && (
        <p role="alert" className="text-sm text-destructive">
          At most 20 files.
        </p>
      )}
      {problem && (
        <p role="alert" className="text-sm text-destructive">
          {problem}
        </p>
      )}
    </div>
  );
}

export type Evidence = { time: string; noTime: boolean; documents: EvidenceDocument[] };
export const NO_EVIDENCE: Evidence = { time: "", noTime: false, documents: [] };

export function evidenceBody(
  e: Evidence,
): { ok: true; transferred_at: number | null; documents: EvidenceDocument[] } | { ok: false; text: string } {
  const at = e.noTime ? null : indianSeconds(e.time);
  if (!e.noTime && at === null)
    return { ok: false, text: "Give the time the bank's evidence shows, or tick that it shows none." };
  if (e.documents.length === 0) return { ok: false, text: "Choose at least one evidence file." };
  if (e.documents.length > 20) return { ok: false, text: "At most 20 files." };
  return { ok: true, transferred_at: at, documents: e.documents };
}

export function EvidenceFields({
  value,
  onChange,
}: {
  value: Evidence;
  onChange: Dispatch<SetStateAction<Evidence>>;
}) {
  const ids = { time: useId(), none: useId() };
  return (
    <>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.time}>Time shown by the bank (Indian time)</Label>
        <Input
          id={ids.time}
          type="datetime-local"
          value={value.time}
          disabled={value.noTime}
          onChange={(e) => onChange({ ...value, time: e.target.value })}
        />
        <p className="text-xs text-muted-foreground">
          Use the time the bank&apos;s evidence shows, not the time you type.
        </p>
      </div>
      <div className="flex items-center gap-2">
        <input
          id={ids.none}
          type="checkbox"
          checked={value.noTime}
          onChange={(e) => onChange({ ...value, noTime: e.target.checked })}
        />
        <Label htmlFor={ids.none}>The evidence shows no time</Label>
      </div>
      <DocumentFields
        documents={value.documents}
        onChange={(next) =>
          onChange((v) => ({ ...v, documents: typeof next === "function" ? next(v.documents) : next }))
        }
      />
    </>
  );
}
