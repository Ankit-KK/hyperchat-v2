"use client";

import { Alert, Button, Input } from "@hyperchat/ui";
import { useCallback, useState, type FormEvent } from "react";
import { agency, type Invitation, type NewInvitation } from "../lib/api";
import { at, PAGE, Pages } from "./roster";
import { Field, Submit, day, message, refusal, text, useRead, type Outcome } from "./ui";

const STATUS: Record<string, string> = {
  active: "open",
  redeemed: "used",
  closed: "closed",
  terminated: "ended",
  expired: "expired",
  revoked: "revoked",
};

/**
 * POST /agency/invitations: an invitation bound to one creator's email. HyperChat sends no email; the link is answered
 * once and never stored, so it is shown once here and gone when hidden or when the page closes.
 */
export function Invitations({ canInvite, signedOut }: { canInvite: boolean; signedOut: () => void }) {
  const [offset, setOffset] = useState(0);
  // one more than a page: the API gives no total, so the extra row says that there is a next page
  const load = useCallback(() => at(offset, agency.invitations(PAGE + 1, offset)), [offset]);
  const list = useRead(load, signedOut);
  const rows = list.data?.invitations.slice(0, PAGE);
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);
  const [created, setCreated] = useState<NewInvitation | null>(null);
  const [revoking, setRevoking] = useState<Invitation | null>(null);

  async function invite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const form = event.currentTarget;
    setPending(true);
    setOutcome(null);
    const result = await agency.invite(text(new FormData(form), "email"));
    setPending(false);
    setOffset(0); // a new invitation is the newest
    list.reload(); // whatever the answer: the list says what happened
    if (result.ok) {
      setCreated(result.data);
      form.reset();
    } else if (result.error.kind === "unauthorized") signedOut();
    else setOutcome(refusal(result));
  }

  async function revoke(invitation: Invitation) {
    setPending(true);
    setOutcome(null);
    const result = await agency.revoke(invitation.id);
    setPending(false);
    setRevoking(null);
    list.reload();
    if (result.ok) setOutcome({ tone: "info", text: `The invitation for ${invitation.email} is revoked.` });
    else if (result.error.kind === "unauthorized") signedOut();
    else setOutcome(refusal(result));
  }

  return (
    <div className="space-y-6">
      {canInvite ? (
        <form method="post" className="max-w-sm space-y-3" onSubmit={(e) => void invite(e)}>
          <h2 className="text-lg font-semibold">Invite a creator</h2>
          <Field
            label="The creator's email"
            name="email"
            type="email"
            autoComplete="off"
            required
            minLength={5}
            maxLength={254}
          />
          <p className="text-sm text-muted-foreground">
            HyperChat sends no email: you get a link to share with this creator yourself. It works for 14
            days, only for this address. The application form records the invitation when the creator applies
            with that address and accepts the creator agreement. The link becomes usable once HyperChat has
            configured the agreement text.
          </p>
          <Submit pending={pending}>Create the invitation link</Submit>
        </form>
      ) : (
        <p className="text-sm">New invitations are not available while the agency is not active.</p>
      )}
      {created && <OneTimeLink invitation={created} onDone={() => setCreated(null)} />}
      <div aria-live="polite">{message(outcome)}</div>

      {revoking && (
        <section aria-label="Confirm" className="space-y-2 rounded-md border border-border p-4">
          <p>
            Revoke the open invitation for {revoking.email}? Its link stops working at once. This cannot be
            undone; you can create a new invitation afterwards.
          </p>
          <div className="flex gap-2">
            <Button variant="destructive" disabled={pending} onClick={() => void revoke(revoking)}>
              Revoke the invitation
            </Button>
            <Button variant="secondary" onClick={() => setRevoking(null)}>
              Keep it
            </Button>
          </div>
        </section>
      )}

      <section className="space-y-2">
        <h2 className="text-lg font-semibold">Your invitations</h2>
        {message(list.failed)}
        {list.failed && (
          <Button size="sm" variant="secondary" onClick={list.reload}>
            Try again
          </Button>
        )}
        {rows?.length === 0 && list.data?.offset === 0 && <p className="text-sm">No invitations yet.</p>}
        {rows && rows.length > 0 && (
          <table className="w-full text-left text-sm">
            <thead>
              <tr>
                <th scope="col">Email</th>
                <th scope="col">Created</th>
                <th scope="col">Expires</th>
                <th scope="col">Status</th>
                <th scope="col">
                  <span className="sr-only">Action</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((i) => (
                <tr key={i.id} className="border-t border-border">
                  <td>{i.email}</td>
                  <td>{day(i.created_at)}</td>
                  <td>{day(i.expires_at)}</td>
                  <td>{STATUS[i.status] ?? i.status}</td>
                  <td>
                    {i.status === "active" && (
                      <Button variant="ghost" size="sm" disabled={pending} onClick={() => setRevoking(i)}>
                        Revoke…
                      </Button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {list.data && rows && (
          <Pages
            offset={list.data.offset}
            count={rows.length}
            more={list.data.invitations.length > PAGE}
            onPage={setOffset}
          />
        )}
        <p className="text-xs text-muted-foreground">
          A status only: the portal never says why an invitation closed or anything about the person.
        </p>
      </section>
    </div>
  );
}

/** The link, once: hidden until asked for, copyable, and gone for good once hidden. */
function OneTimeLink({ invitation, onDone }: { invitation: NewInvitation; onDone: () => void }) {
  const [shown, setShown] = useState(false);
  const [copied, setCopied] = useState(false);
  return (
    <Alert className="space-y-2">
      <p>
        Invitation created; its link works until {day(invitation.expires_at)}. It is shown only now: HyperChat
        does not keep it.
      </p>
      {shown ? (
        <Input
          readOnly
          aria-label="Invitation link"
          value={invitation.url}
          onFocus={(e) => e.target.select()}
        />
      ) : (
        <Button variant="secondary" size="sm" onClick={() => setShown(true)}>
          Show the link
        </Button>
      )}
      <div className="flex gap-2">
        <Button
          variant="secondary"
          size="sm"
          onClick={() =>
            void navigator.clipboard.writeText(invitation.url).then(
              () => setCopied(true),
              () => setShown(true),
            )
          }
        >
          {copied ? "Copied" : "Copy the link"}
        </Button>
        <Button size="sm" onClick={onDone}>
          I have shared it: hide the link
        </Button>
      </div>
    </Alert>
  );
}
