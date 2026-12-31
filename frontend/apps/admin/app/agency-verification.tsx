"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import { partners, type Ctx, type VerificationEvent } from "../lib/admin";
import {
  VERIFICATION_FIELDS,
  longNumberHint,
  payoutText,
  verificationApproval,
  verificationBody,
} from "../lib/funds";
import { when } from "./applications";
import type { useGuard } from "./approval";
import { useRun } from "./kyc";
import { useList } from "./paging";

type Guard = ReturnType<typeof useGuard>["guard"];
type Agency = { id: string; name: string; status: string };

/**
 * An agency's payee verification (backend 0104, G7). Masked payment details only: the API refuses a full account
 * number and never returns the evidence. The newest event decides, and a revocation stops invoice approval and
 * payment at once. Recording a verification pays nothing. While no country is enabled, the API refuses to verify and
 * says so (country_not_enabled): its sentence is shown as it is. Both actions always need a passkey, and a verification
 * is approved for exactly the details, reason and evidence entered here, a revocation for its reason and evidence.
 */
export function AgencyVerification({ agency, ctx, guard }: { agency: Agency; ctx: Ctx; guard: Guard }) {
  const data = useList(ctx, () => partners.verification(agency.id), [agency.id]);
  const { busy, note, run } = useRun(ctx, data.reread);
  const ids = { evidence: useId(), reason: useId() };
  const base = useId();
  const [fields, setFields] = useState<Record<string, string>>({});
  const [evidence, setEvidence] = useState("");
  const [reason, setReason] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const read = data.data;

  const newest = read?.events[0];
  const hint = longNumberHint(fields);

  function submit(action: "verify" | "revoke") {
    const built = verificationBody({ action, fields, evidence, reason });
    setProblem(built.ok ? null : built.text);
    if (!built.ok) return;
    void run(
      async () => {
        const params = await verificationApproval(built.body, newest?.id ?? null);
        return guard(
          { action: "agency.verification.record", target: `agency:${agency.id}`, params },
          params,
          (g) => partners.recordVerification(agency.id, built.body, g),
          {
            who:
              `the agency "${agency.name}"` +
              (action === "revoke" && newest ? ` recorded as: ${eventLine(newest)}` : ""),
            always: true,
          },
        );
      },
      () => (action === "verify" ? "Verification recorded." : "Verification revoked."),
    ).then((ok) => ok && (setFields({}), setEvidence(""), setReason("")));
  }

  return (
    <section
      aria-label={`Verification of ${agency.name}`}
      className="space-y-2 rounded-md border border-border p-3"
    >
      <h4 className="font-semibold">Verification</h4>
      {data.retry}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {read && (
        <>
          <p>
            {read.verified ? "Verified for the agency's current country." : "Not verified."}{" "}
            {payoutText(read.payouts)}
          </p>
          <details>
            <summary className="cursor-pointer">History ({read.events.length})</summary>
            <ul className="mt-1 space-y-1">
              {read.events.map((e) => (
                <li key={e.id}>{eventLine(e)}</li>
              ))}
            </ul>
          </details>
        </>
      )}
      {agency.status !== "closed" && (
        <form
          method="post"
          aria-label="Record a verification"
          className="space-y-2"
          onSubmit={(e) => e.preventDefault()}
        >
          <p className="text-xs text-muted-foreground">
            Masked details only: never a full account number. Long numbers are refused, except as tax or
            registration numbers. Fill in what the agency&apos;s country requires.
          </p>
          <div className="flex flex-wrap gap-2">
            {VERIFICATION_FIELDS.map(([key, label]) => (
              <div key={key} className="flex flex-col gap-1">
                <Label htmlFor={`${base}-${key}`}>{label}</Label>
                <Input
                  id={`${base}-${key}`}
                  value={fields[key] ?? ""}
                  maxLength={200}
                  onChange={(e) => setFields({ ...fields, [key]: e.target.value })}
                />
              </div>
            ))}
          </div>
          <p role="status" className="text-sm">
            {hint}
          </p>
          <div className="flex flex-wrap items-end gap-2">
            <div className="flex flex-col gap-1">
              <Label htmlFor={ids.evidence}>Evidence (documents or notes; kept, never shown again)</Label>
              <Input
                id={ids.evidence}
                value={evidence}
                maxLength={1000}
                onChange={(e) => setEvidence(e.target.value)}
              />
            </div>
            <div className="flex flex-col gap-1">
              <Label htmlFor={ids.reason}>Reason (required to revoke)</Label>
              <Input
                id={ids.reason}
                value={reason}
                maxLength={500}
                onChange={(e) => setReason(e.target.value)}
              />
            </div>
            <Button
              type="button"
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => submit("verify")}
            >
              Record the verification…
            </Button>
            {read?.verified && (
              <Button
                type="button"
                size="sm"
                variant="secondary"
                disabled={busy}
                onClick={() => submit("revoke")}
              >
                Revoke the verification…
              </Button>
            )}
          </div>
          {problem && (
            <p role="alert" className="text-sm text-destructive">
              {problem}
            </p>
          )}
        </form>
      )}
    </section>
  );
}

function eventLine(e: VerificationEvent): string {
  const bits = [
    e.legal_name,
    e.country_code,
    e.payout_method?.replace(/_/g, " "),
    e.bank_code && `bank ${e.bank_code}`,
    e.account_last4 && `account ending ${e.account_last4}`,
    e.beneficiary_ref && `beneficiary ${e.beneficiary_ref}`,
    e.reason,
  ].filter(Boolean);
  return `${when(e.verified_at)} · ${e.action}${bits.length ? ` · ${bits.join(" · ")}` : ""}`;
}
