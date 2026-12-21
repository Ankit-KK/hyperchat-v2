"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import { identityMatches, type Ctx, type IdentityCase } from "../lib/admin";
import { when } from "./applications";
import { useGuard } from "./approval";
import { useRun } from "./kyc";
import { useList } from "./paging";

/**
 * The identity match queue (backend 0082): two creator owners whose verification carries the same PAN fingerprint.
 * The API gives the two accounts and their pages, never a PAN or a digest. A decision only records; any change to an
 * account is a separate, manual action. Only the named reviewer may decide, always with a passkey.
 * Read only when asked for: the queue names accounts.
 */
export function IdentityMatches({ ctx }: { ctx: Ctx }) {
  const [shown, setShown] = useState(false);
  return (
    <section aria-labelledby="identity-heading" className="space-y-3 text-sm">
      <h3 id="identity-heading" className="text-base font-semibold">
        Identity matches
      </h3>
      <p className="text-muted-foreground">
        Two creator accounts verified with the same PAN. Only the named identity reviewer can decide a case;
        another administrator is refused, and only after the passkey step. A decision records it and changes
        no account.
      </p>
      {shown ? (
        <Cases ctx={ctx} />
      ) : (
        <Button size="sm" variant="secondary" onClick={() => setShown(true)}>
          Show the cases
        </Button>
      )}
    </section>
  );
}

const DECISIONS = { same_person: "Same person", different_people: "Different people" } as const;
type Decision = keyof typeof DECISIONS;

function Cases({ ctx }: { ctx: Ctx }) {
  const { guard, panel } = useGuard(ctx);
  const list = useList(ctx, () => identityMatches.list(), []);
  const { busy, note, run } = useRun(ctx, list.reread);
  return (
    <>
      {panel}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {list.retry}
      {list.data && list.data.cases.length === 0 && <p className="text-muted-foreground">No cases.</p>}
      <ul className="space-y-3">
        {list.data?.cases.map((c) => (
          <Case
            key={c.case_id}
            item={c}
            busy={busy}
            decide={(decision, reason, who) =>
              run(
                () =>
                  guard(
                    { action: "kyc.identity_match.resolve", target: `identity-match-case:${c.case_id}` },
                    { decision },
                    (grant) => identityMatches.resolve(c.case_id, { decision, reason }, grant),
                    { who, always: true },
                  ),
                () => `Recorded: ${DECISIONS[decision].toLowerCase()}. No account was changed.`,
              )
            }
          />
        ))}
      </ul>
    </>
  );
}

const account = (email: string, pages: string[]) =>
  `${email}${pages.length ? ` (${pages.map((slug) => `/${slug}`).join(", ")})` : ""}`;

function Case({
  item: c,
  busy,
  decide,
}: {
  item: IdentityCase;
  busy: boolean;
  decide: (decision: Decision, reason: string, who: string) => Promise<boolean>;
}) {
  const id = useId();
  const [reason, setReason] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const low = account(c.email_low, c.creators_low);
  const high = account(c.email_high, c.creators_high);

  function choose(decision: Decision) {
    const text = reason.trim();
    if (text.length < 10 || text.length > 500) return setProblem("Give the reason in 10 to 500 characters.");
    setProblem(null);
    void decide(decision, text, `${low} and ${high}`).then((ok) => ok && setReason(""));
  }

  return (
    <li className="space-y-2 rounded-md border border-border p-3">
      <p>
        <span className="font-medium">{low}</span> and <span className="font-medium">{high}</span>
      </p>
      <p className="text-muted-foreground">Opened {when(c.opened_at)}</p>
      {c.decision ? (
        <p>
          Decided {when(c.resolved_at)}: {DECISIONS[c.decision as Decision] ?? c.decision}
          {c.reason ? ` · ${c.reason}` : ""}
        </p>
      ) : (
        <div className="flex flex-wrap items-end gap-2">
          <div className="flex flex-col gap-1">
            <Label htmlFor={id}>Reason for the decision (required)</Label>
            <Input id={id} value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
          </div>
          {(Object.keys(DECISIONS) as Decision[]).map((d) => (
            <Button key={d} size="sm" variant="secondary" disabled={busy} onClick={() => choose(d)}>
              {DECISIONS[d]}…
            </Button>
          ))}
          {problem && (
            <p role="alert" className="w-full text-destructive">
              {problem}
            </p>
          )}
        </div>
      )}
    </li>
  );
}
