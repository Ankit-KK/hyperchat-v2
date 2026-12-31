"use client";

import type { ApiResult, StepUpAction } from "@hyperchat/api-client";
import { Button } from "@hyperchat/ui";
import { useCallback, useRef, useState } from "react";
import { major, type Ctx } from "../lib/admin";
import { adminApi } from "../lib/api";
import { VERIFICATION_FIELDS } from "../lib/funds";
import { amountText, refundedText } from "../lib/refunds";
import { account, indianText } from "../lib/transfers";
import { withStepUp, type Expected } from "../lib/stepup";

/** 0112: collected from the decision itself and sent by the worker while onboarding email is on. */
const DECISION_EMAIL =
  "The applicant is told the decision by email (once onboarding email is on), without any reason.";

const KIND: Record<string, string> = {
  streamer: "creator account",
  user: "plain account",
  admin: "administrator",
};
/** The bank details of the verification a clearance names, for the words only. */
export type Payee = {
  id: string;
  legal_name: string;
  payout_method: string;
  account_last4: string | null;
  bank_code: string | null;
};
/** The account a new owner's id was read as. */
export type NewOwner = { id: string; email: string; role: string };

/**
 * What an approval does, in plain words, from the exact values the passkey will sign (never from the form). `who`
 * names the creator or account the caller is acting on, for the words only (the values stay the API's); `owner` is
 * named only when the approved values hold exactly its id.
 */
export function describe(
  { action, target, params }: StepUpAction,
  who = "this creator",
  owner?: NewOwner,
  payee?: Payee,
): string {
  const p = params as Record<string, unknown>;
  const s = (key: string) => String(p[key] ?? "");
  const money = () => major(Number(p.amount_minor), s("currency"));
  const evidence = () =>
    (Array.isArray(p.documents) ? (p.documents as { kind: string; sha256: string }[]) : [])
      .map((d) => `${d.kind} (fingerprint ${d.sha256.slice(0, 12)}...)`)
      .join("; ");
  const time = () =>
    p.transferred_at == null
      ? "no time shown by the bank"
      : `at ${indianText(Number(p.transferred_at))}, Indian time`;
  const record = () => `on ${s("paid_on")}, ${time()}, reference '${s("reference")}'`;
  const named =
    owner && owner.id === p.user_id
      ? ` The new owner is ${owner.email} (${KIND[owner.role] ?? owner.role}).`
      : "";
  /** A captured payment as the API holds it (0134): null is "not known"; 0 refunded means no signed refund. */
  const payment = () => {
    const known = (key: string) => (p[key] == null ? "not known" : s(key));
    return `${target.replace(/^payment:/, "")} (${amountText(p.amount_minor, p.currency)}, ${known("provider")} account ${known("account")}, order ${known("order_id")}; signed refunds so far: ${refundedText(p.refunded_minor, p.currency)})`;
  };
  switch (action) {
    case "creator.create":
      return `Create the creator "${s("name")}" at /${s("slug")}, paid into the "${s("razorpay_account")}" payment account. It starts pending: not live and with no owner until someone activates it.`;
    case "creator.activate":
      return `Activate ${who}: its public page goes live at once and it can take donations. The first time, its owner is told by email (once onboarding email is on).`;
    case "creator.reactivate":
      return `Reactivate ${who}: its public page comes back and it can take donations again.`;
    case "ledger.settlement.import":
      return `Record the ${s("provider")} settlement file (${s("rows")} rows, amounts in ${s("amount_unit")} units, SHA-256 ${s("sha256").slice(0, 12)}…) as evidence. It writes no ledger entry and moves no money.`;
    case "ledger.settlement.receipt": {
      const amount = Number(p.amount_minor);
      const about = `${s("provider")} (${s("stage")}), settlement ${s("settlement_ref") || "not given"}, bank reference ${s("reference") || "not given"}, received on ${s("received_on")}, account ${p.bank_last4 ? `ending ${s("bank_last4")}` : "not given"}, documents SHA-256 ${s("documents_sha256") || "none"}. Note: ${s("note") || "none"}. It writes no ledger entry and moves no money.`;
      if (amount === 0) return `Withdraw the bank receipt ${s("supersedes")}: ${about}`;
      return `Record a bank receipt of ${major(amount, s("currency"))}${p.supersedes ? `, replacing the receipt ${s("supersedes")}` : ""}: ${about}`;
    }
    case "ledger.settlement.transfer": {
      const parts = (key: string) => (Array.isArray(p[key]) ? (p[key] as Record<string, unknown>[]) : []);
      const list = (key: string, text: (x: Record<string, unknown>) => string) =>
        parts(key).map(text).join("; ") || "none";
      const known = (key: string) => (p[key] === null || p[key] === undefined ? "unknown" : s(key));
      return `Record an international transfer of ${major(Number(p.sent_minor), s("source_currency"))}${p.supersedes ? `, replacing the transfer ${s("supersedes")}` : ""}. Payouts covered: ${list("payouts", (x) => `${String(x.payout_ref)} ${major(Number(x.covered_minor), s("source_currency"))}`)}. INR received: ${p.received_inr_paise ? major(Number(p.received_inr_paise), "INR") : "unknown"}, rate ${known("rate")}, bank reference ${known("reference")}, sent on ${known("sent_on")}, received on ${known("received_on")}. Deductions: ${list("deductions", (x) => `${String(x.reason)} ${major(Number(x.amount_minor), String(x.currency))}`)}. Kept by the partner, unclassified: ${list("retentions", (x) => major(Number(x.amount_minor), String(x.currency)))}. Documents SHA-256 ${s("documents_sha256")}. Note: ${s("note") || "none"}. It writes no ledger entry, makes nothing payable and moves no money.`;
    }
    case "creator.fee_rate.set":
      return `Set the platform fee of ${who} to ${Number(p.fee_bp) / 100}% from ${p.effective_from ? s("effective_from") : "now"}. Only donations created from then on use it: no past donation changes and no money moves. Reason: ${s("reason")}`;
    case "kyc.identity_match.resolve":
      return `Record that ${who} are ${s("decision") === "same_person" ? "the same person" : "different people"}. This only records the decision: it changes no account, page, payout or partnership.`;
    case "creator.suspend":
      return `Suspend ${who}: its public page disappears, as if it did not exist, and it refuses new donations. Its owner keeps the dashboard, the OBS links and the history. Reason: ${s("reason")}`;
    case "creator.owner.assign":
      return `Make the account ${s("user_id")} the owner of ${who}.${named} Any OBS links ${who} already has stop working. If ${who} is live and that account has no approved identity verification, ${who} stops taking new donations until it has one.`;
    case "creator.owner.transfer":
      return `Move ${who} from the account ${s("expected_owner_id")} to the account ${s("user_id")}.${named} The current owner is signed out everywhere and loses this creator's dashboard. All its OBS links stop working at once: the new owner makes new ones.`;
    case "admin.user.change":
      return (
        `Set ${who} to: ${KIND[s("role")] ?? s("role")}, ${p.is_active === false ? "DEACTIVATED" : "active"}, ` +
        `${p.streamer_id ? `linked to the creator ${s("streamer_id")}` : "not linked to any creator"}. ` +
        "They are signed out everywhere." +
        (p.is_active === false
          ? " A deactivated account cannot sign in, and its open password-reset links stop working."
          : "")
      );
    case "admin.user.email":
      return `Change the email of ${who} to ${s("email")}. They are signed out everywhere, their open reset and verification links stop working, their Google sign-in links are removed, and the new email is unverified. No email is sent.`;
    case "user.sessions.revoke":
      return `Sign ${who} out everywhere: every open session of this account ends. Nothing else changes.`;
    case "kyc.restriction.add":
      return `Restrict ${who} (${s("reason")}): it stops taking new donations and cannot be activated until HyperChat's operator lifts the restriction (only the operator can). Any grace it has ends now. Its public page stays.`;
    case "kyc.grace.revoke":
      return `End all of ${who}'s KYC grace. While enforcement is active, a creator that relied on it stops taking new donations until its owner's identity is verified, and grace is never granted again for this owner. Reason: ${s("reason")}`;
    case "kyc.refresh":
      return `Ask the verification provider again for ${who}'s newest result. It never approves anyone; it can record a decline or an expiry, which stops new donations to their creators and can hold their payouts.`;
    case "kyc.payout_hold.clear":
      return `Release the payout hold of ${who}: payouts held because they verified without a PAN card are no longer held, and the hold is not opened again for the same verification. Donations and the public page are not affected.`;
    case "payment.capture.resolve": {
      const how: Record<string, string> = {
        refunded: `Record that the payment ${payment()} was refunded by hand in the Razorpay dashboard (refund ${s("refund_id")}).`,
        not_charged: `Record that the payment ${payment()} was never charged, with no refund id.`,
        duplicate: `Record the payment ${payment()} as a duplicate, with no refund id.`,
      };
      return `${how[s("resolution")] ?? `Record the payment ${payment()} as "${s("resolution")}".`} It then leaves this list. This only records it: it never refunds anything and moves no money. Make any refund in the Razorpay dashboard first.`;
    }
    // Partners and agencies (0062-0074): no action here pays an agency or moves money.
    case "partner_key.create":
      return `Create a new API key for the partner "${s("partner_slug")}". The key is shown once, here, and only its hash is kept. The partner's existing keys keep working until you revoke them.`;
    case "partner_key.revoke":
      return `Revoke the API key ${who} for good: requests with it are refused from now on. The partner's other keys keep working.`;
    case "agency.application.approve":
      return `Approve the agency application of "${s("organization_name")}" (contact ${s("email")}): an active agency is created. It gets no account, no commission rate and no right to invoice yet. ${DECISION_EMAIL}`;
    case "agency.application.reject":
      return `Reject the agency application of ${who} (${s("email")}). ${DECISION_EMAIL} They may apply again. Reason: ${s("reason")}`;
    case "application.reject":
      return `Reject the creator application of ${who} (${s("email")}). No creator is made, and the application can be reopened later. Reason: ${s("reason")}`;
    case "creator.rename":
      return `Rename the creator "${s("old_name")}" to "${s("name")}", shown at once on its public page. Its page address stays. Its owner has not asked for this here: the record says an administrator did it.`;
    case "agency.owner.invite":
      return `Email an owner invitation for ${who} to ${s("email")}. Any earlier open owner invitation stops working. The owner account is created only if they accept within 7 days.`;
    case "agency.suspend":
      return `Suspend ${who} (cause: ${s("cause")}). Its commission keeps being recorded but is held, it cannot submit invoices and none is approved.${p.cause === "for_cause" ? " A for-cause hold opens that only the owner's recorded decision can close." : ""}`;
    case "agency.reinstate":
      return `Reinstate ${who}: it can submit invoices again. Held commission is not released by this; the owner records that.`;
    case "agency.close": {
      // agency_portal_access (0080): only these two causes leave a closed agency its restricted portal
      const access = ["agency_request", "admin_decision"].includes(s("cause"))
        ? "is signed out, but can sign in again to see its balance and submit invoices for what it earned, unless a for-cause hold keeps it locked out"
        : "is signed out and cannot sign in again";
      return `Close ${who} for good (cause: ${s("cause")}). It can never reopen; every partnership it has with a creator ends; its open invitations are withdrawn; everyone signed in to its portal ${access}. No money moves: invoices already submitted stay reviewable and nothing it has earned is cancelled.`;
    }
    case "agency.classify":
      return p.classification === "real"
        ? `Mark ${who} as a real agency: the public statistics count it and its creators. Nothing else changes: not its partnerships, commission, invoices or holds.`
        : `Mark ${who} as a test agency: the public statistics leave it and its creators out. Nothing else changes: not its partnerships, commission, invoices or holds.`;
    case "creator.classify":
      return p.classification === "real"
        ? `Mark ${s("creators")} creator(s) as real: ${who}. The public statistics count a real creator unless it belongs to an agency that is not marked real. Nothing else changes: not its page, donations, fees, commission or payouts.`
        : `Mark ${s("creators")} creator(s) as a test: ${who}. The public statistics leave them and all their donations out. Nothing else changes: not their pages, donations, fees, commission or payouts.`;
    case "agency.commission.release":
      return `Release ${s("count")} held commission${p.count === 1 ? "" : "s"} of ${who}, ${major(Number(p.net_minor), s("currency"))} in total. This only lifts the hold: the agency can then count the amount toward an invoice. Nothing is paid, and a release cannot be taken back here. Reason: ${s("reason")}`;
    case "agency.affiliation.clear":
      return `Clear the partnership ${who}: it moves on to the creator's identity check. Nothing becomes active yet, no commission is earned and no money moves.`;
    case "agency.affiliation.refuse":
      return `Refuse the partnership ${who}: the agency sees the invitation as closed, with no reason given. No email is sent and no money moves.`;
    case "agency.affiliation.terminate":
      return `End the partnership ${who} for good (cause: ${s("cause")}): from now on it earns no commission and no new rate can be set. Its history stays and nothing earned before is cancelled. No money moves.`;
    case "agency.termination_request.refuse":
      return `Refuse the request to end the partnership ${who}: the partnership continues unchanged. Whoever asked sees that it was refused, but not your note.`;
    case "agency.commission.set": {
      const from = Number(p.effective_from);
      const date =
        Number.isFinite(from) && from > 0
          ? new Date(from * 1000).toLocaleString("en-IN")
          : s("effective_from");
      return `Set the commission rate of the partnership ${who} to ${Number(p.rate_bp) / 100}% (${s("rate_bp")} basis points) from ${date}. Earlier rates, earlier earnings and invoices are not changed, and nothing is paid. Commission recorded from that date is held, as all agency earnings are today.`;
    }
    case "agency.invoice_threshold.set":
      return `Set the balance ${who} must reach before it can submit an invoice in ${s("currency")} to ${major(Number(p.minimum_minor), s("currency"))} (${s("minimum_minor")} in minor units). It only controls when the agency may submit an invoice; it moves no money and pays nothing.`;
    case "agency.invoice.decide": {
      const what: Record<string, string> = {
        review: `Start reviewing the invoice ${who}.`,
        approve: `Mark the invoice ${who} as an approved claim. This is not a payment: nothing is paid to the agency, by this or by anything else here.`,
        reject: `Reject the invoice ${who}: the amount it reserved goes back to the agency's available balance.`,
        invalidate: `Withdraw the approval of the invoice ${who}: the amount it reserved goes back to the agency's available balance.`,
      };
      return `${what[s("action")] ?? `"${s("action")}" the invoice ${who}.`} No money moves.`;
    }
    case "agency.invoice.pay":
      return `Record that the invoice ${who} was paid in full by ${s("method")} ${record()}. Evidence: ${evidence()}. This only records a payment made by hand outside HyperChat: it moves no money and calls no payment provider.`;
    case "agency.invoice.payment.void":
      return `Void the recorded payment of the invoice ${who}: the invoice reads approved again. This changes the record only; any money already sent is not recalled. A new payment needs a new reference.`;
    case "agency.invoice.payment.correct":
      return `Record again that the invoice ${who} was paid by ${s("method")} ${record()}, correcting the voided record ${s("corrects")}. Evidence: ${evidence()}. The voided record stays; this changes the record only and moves no money.`;
    case "agency.invoice.clear": {
      if (!payee || payee.id !== p.payee_verification)
        return "The bank details these values name are not the ones shown. Cancel and check again.";
      return `Allow one transfer of ${money()} for the invoice ${s("invoice_number")} of the agency ${s("agency")}, to ${payee.legal_name}, ${payee.payout_method}, ${account(payee)} (verification ${s("payee_verification")}). It is valid for 24 hours from now. It ends earlier if the bank details or the recorded owner change. This moves no money. Make the transfer only once.`;
    }
    case "agency.transfer.report": {
      const replaces = p.corrects
        ? ` It replaces the report ${s("corrects")}, which stays in the history.`
        : "";
      return `Report that ${money()} left for the invoice ${who} of the agency ${s("agency")} ${record()}. Evidence: ${evidence()}. This is not a payment record, does not change the paid amount and moves no money. It blocks the invoice until the owner has decided, or until the transfer is recorded as its payment. The owner is told.${replaces} Reason: '${s("reason")}'`;
    }
    case "agency.transfer.exception.resolve": {
      const about = `the transfer of ${money()}, reference '${s("reference")}', was ${p.outcome === "confirmed" ? "" : "not "}for the invoice ${s("invoice")} of the agency ${s("agency")}. Evidence: ${evidence()}. The transfer does not become authorized by this`;
      return p.outcome === "confirmed"
        ? `Decide that ${about}, and no money moves. If this report blocked the payment record, that block can end. Reason: '${s("reason")}'`
        : `Decide that ${about}. An open clearance of the invoice stays open. If the invoice has no open clearance and nothing else blocks it, it can be cleared and paid again. No money moves by this. Reason: '${s("reason")}'`;
    }
    case "agency.verification.record":
      return s("action") === "revoke"
        ? `Revoke the verification of ${who}: approving and paying its invoices stops at once. Reason: ${s("reason")}. The approval covers exactly this verification (${s("verification_id")}), this reason and the evidence recorded with it (fingerprint ${s("evidence_sha256").slice(0, 12)}…).`
        : `Record that ${who} is verified in ${s("country_code")} with these identity and payment details: ${VERIFICATION_FIELDS.filter(
            ([key]) => p[key] != null,
          )
            .map(([key, label]) => `${label}: ${s(key)}`)
            .join(
              "; ",
            )}.${p.reason == null ? "" : ` Reason: ${s("reason")}.`} The approval covers exactly these details and the evidence you entered (fingerprint ${s("evidence_sha256").slice(0, 12)}…): change anything and it must be approved again. It lets its invoices be approved and, once agency payments are switched on, paid. It pays nothing.`;
    case "agency.affiliation.activate":
      return `Activate the partnership ${who}: it becomes effective from now. No commission is earned for anything before now and no money moves. It is refused while the identity check against existing creators is unavailable or finds a match.`;
    case "payment.refund.confirm":
      return `Record that the refund of the duplicate payment ${payment()} was ${p.provider === "stripe" ? "asked of the partner" : "made in the provider's dashboard"}, reference ${s("reference")}: "${s("reason")}". The payment then reads "confirmed", not "refunded": a refund counts only with the provider's signed evidence. It cannot be taken back here. This only records it: it never refunds anything and moves no money.`;
    case "creator.soundboard":
      return p.enabled === true
        ? `Allow ${who} to use the Custom Soundboard. Its owner still has to accept the Custom Soundboard terms.`
        : `Turn off the Custom Soundboard for ${who}.`;
    case "application.approve":
      return `Approve this application and create the creator "${s("name")}" at /${s("slug")} (not live until it is activated), paid into the "${s("razorpay_account")}" payment account, for the applicant ${s("email")}.`;
    case "application.reopen":
      return "Reopen this rejected application, so it can be reviewed again.";
    case "application.invite":
      return "Send the applicant their account invitation; any earlier open invitation link stops working.";
    case "admin.invite":
      return p.role === "admin"
        ? `Invite ${s("email")} as an ADMINISTRATOR, with full administration access.`
        : `Invite ${s("email")} as a ${s("role")}, linked to the creator ${s("streamer_id")}.`;
    default:
      return `Approve "${action}".`;
  }
}

/**
 * The approval step: `approve(action, mode)` shows what will happen and to whom, next to the exact values, and resolves
 * when the administrator approves or cancels. "passkey": the passkey prompt follows. "draft": a passkey-bound change
 * while enforcement is not active, so this confirmation alone sends it (and the text says so). "confirm": a change that
 * never takes a passkey but is always asked first.
 */
type Mode = "passkey" | "draft" | "confirm";

export function useApproval() {
  const [asked, setAsked] = useState<{
    action: StepUpAction;
    mode: Mode;
    who?: string;
    owner?: NewOwner;
    payee?: Payee;
  } | null>(null);
  const answer = useRef<((yes: boolean) => void) | null>(null);
  const approve = useCallback(
    (action: StepUpAction, mode: Mode = "passkey", who?: string, owner?: NewOwner, payee?: Payee) =>
      new Promise<boolean>((resolve) => {
        answer.current?.(false); // an approval still open elsewhere on the page is declined, never left hanging
        answer.current = resolve;
        setAsked({ action, mode, who, owner, payee });
      }),
    [],
  );
  const decide = (yes: boolean) => {
    answer.current?.(yes);
    answer.current = null;
    setAsked(null);
  };
  /** A clearance whose signed verification is not the one whose bank details are shown: never asked of the passkey. */
  const unshown =
    asked?.action.action === "agency.invoice.clear" &&
    asked.payee?.id !== (asked.action.params as Record<string, unknown>).payee_verification;
  const panel = asked && (
    <section
      aria-labelledby="approval-heading"
      className="space-y-3 rounded-md border-2 border-primary p-4 text-sm"
    >
      <h3 id="approval-heading" className="text-base font-semibold">
        {asked.mode === "passkey" ? "Approve with your passkey" : "Confirm this change"}
      </h3>
      <p>{describe(asked.action, asked.who, asked.owner, asked.payee)}</p>
      {asked.mode === "draft" && (
        <p className="text-muted-foreground">
          No passkey is used yet: passkey approval is not switched on, so confirming sends it straight away.
        </p>
      )}
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 font-mono text-xs">
        <dt className="text-muted-foreground">action</dt>
        <dd className="break-all">{asked.action.action}</dd>
        <dt className="text-muted-foreground">target</dt>
        <dd className="break-all">{asked.action.target}</dd>
        {Object.entries(asked.action.params).map(([key, value]) => (
          <div key={key} className="contents">
            <dt className="text-muted-foreground">{key}</dt>
            <dd className="break-all">{JSON.stringify(value)}</dd>
          </div>
        ))}
      </dl>
      <div className="flex gap-2">
        <Button size="sm" disabled={unshown} onClick={() => decide(true)}>
          {asked.mode === "passkey" ? "Approve with passkey" : "Confirm and send"}
        </Button>
        <Button size="sm" variant="secondary" onClick={() => decide(false)}>
          Cancel
        </Button>
      </div>
    </section>
  );
  /** Closes an open approval as declined (the pending change is not sent), e.g. when another row is picked. */
  const cancel = useCallback(() => {
    answer.current?.(false);
    answer.current = null;
    setAsked(null);
  }, []);
  return { approve, panel, cancel };
}

const NOT_CONFIRMED = {
  ok: false as const,
  error: {
    kind: "http" as const,
    status: 403,
    error: "The change was not confirmed.",
    code: "not_confirmed",
  },
};

/**
 * A sensitive change. Enforcement "active": withStepUp, asked first with `preview` (the values about to be sent). Any
 * other state: the API never asks for a passkey, so the same plain-words confirmation is shown first, with the
 * same values, and only a confirmation sends the request (once, no grant). `passkey: false`: a change
 * no route binds to a passkey (suspend, sessions/revoke) that is still always asked first. `always`: the API asks for
 * the passkey in every enforcement state, so its first answer comes before any change and gives the exact values.
 */
export function useGuard(ctx: Ctx) {
  const { approve, panel, cancel } = useApproval();
  const guard = <T,>(
    expect: Expected & { target: string },
    preview: Record<string, unknown>,
    send: (grant: string | null) => Promise<ApiResult<T>>,
    {
      passkey = true,
      who,
      always = false,
      owner,
      payee,
    }: { passkey?: boolean; who?: string; always?: boolean; owner?: NewOwner; payee?: Payee } = {},
  ): Promise<ApiResult<T>> => {
    // always: a step-up the API requires even while enforcement is draft: never the draft shortcut
    if (always || (passkey && ctx.enforcement === "active"))
      return withStepUp({
        send,
        expect,
        preview: always ? undefined : { action: expect.action, target: expect.target, params: preview },
        approve: (a) => approve(a, "passkey", who, owner, payee),
        api: adminApi,
        admin: ctx.admin,
        credentials: ctx.credentials,
      }) as Promise<ApiResult<T>>;
    return (async () =>
      (await approve(
        { action: expect.action, target: expect.target, params: preview },
        passkey ? "draft" : "confirm",
        who,
        owner,
        payee,
      ))
        ? send(null)
        : (NOT_CONFIRMED as ApiResult<T>))();
  };
  return { guard, panel, cancel, active: ctx.enforcement === "active" };
}

/** An invitation link: shown once, hidden until asked for, copied without being shown, kept in memory only. */
export function SecretLink({
  url,
  onDone,
  label = "Invitation link",
  noun = "link",
}: {
  url: string;
  onDone: () => void;
  label?: string;
  noun?: string;
}) {
  const [shown, setShown] = useState(false);
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(url);
      setCopied(true);
    } catch {
      setShown(true); // no clipboard: show it so it can be copied by hand
    }
  }
  return (
    <div className="space-y-2 rounded-md border border-border p-3 text-sm">
      <p className="font-medium">{label}. It will not be shown again.</p>
      {shown ? (
        <code className="block break-all rounded-md bg-muted p-2 text-xs">{url}</code>
      ) : (
        <p className="text-muted-foreground">Hidden.</p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button size="sm" variant="secondary" onClick={() => void copy()}>
          Copy {noun}
        </Button>
        <Button size="sm" variant="secondary" onClick={() => setShown((s) => !s)}>
          {shown ? `Hide ${noun}` : `Show ${noun}`}
        </Button>
        <Button size="sm" onClick={onDone}>
          Done
        </Button>
      </div>
      <p aria-live="polite" className="text-xs">
        {copied && `${noun[0]!.toUpperCase()}${noun.slice(1)} copied.`}
      </p>
    </div>
  );
}
