"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState, type FormEvent } from "react";
import {
  major,
  partners,
  oneLine,
  type Affiliation,
  type AffiliationDetail,
  type Agency,
  type AgencyApplication,
  type AgencyApplicationDetail,
  type CloseCause,
  type CommissionRates,
  type Ctx,
  type EndCause,
  type HeldCommission,
  type PartnerKey,
} from "../lib/admin";
import { sha256Hex } from "../lib/canonical";
import { when } from "./applications";
import { AgencyMargins, AgencyProfile, AgencyStatus, MarginWarnings } from "./agency-detail";
import { SecretLink, useGuard } from "./approval";
import { useRun } from "./kyc";
import { Pager, useList } from "./paging";
import { TerminationRequests } from "./termination-requests";

/**
 * Partners and agencies (phase 5g), against main's routes only: partner API keys, agency applications, agencies
 * (owner invitation, closing) and agency-creator partnerships (review, end, commission rates). Every change is asked
 * first in plain words beside its exact values, sent once and read back. Nothing here pays an agency or moves money:
 * the words of each action say what it does and does not do (checked against its route and database function).
 * Not built: the commission-rate list's above_domestic_break_even, and the fee, cost, break-even and margin fields
 * PR #316 (0081) brings instead; whatever waits for the unmerged agency PRs #287, #299 and #303.
 */
type View = "keys" | "applications" | "agencies" | "partnerships" | "endings";
type Guard = ReturnType<typeof useGuard>["guard"];

export function Partners({ ctx }: { ctx: Ctx }) {
  const [view, setView] = useState<View>("applications");
  const { guard, panel, cancel } = useGuard(ctx);
  const pick = (v: View) => {
    cancel();
    setView(v);
  };
  return (
    <section aria-labelledby="partners-heading" className="space-y-4">
      <h2 id="partners-heading" className="text-lg font-semibold">
        Partners and agencies
      </h2>
      <div className="flex flex-wrap gap-2" role="group" aria-label="Partner views">
        {(
          [
            ["applications", "Agency applications"],
            ["agencies", "Agencies"],
            ["partnerships", "Partnerships"],
            ["endings", "Requests to end one"],
            ["keys", "Partner API keys"],
          ] as const
        ).map(([key, label]) => (
          <Button
            key={key}
            size="sm"
            variant={view === key ? "primary" : "secondary"}
            aria-pressed={view === key}
            onClick={() => pick(key)}
          >
            {label}
          </Button>
        ))}
      </div>
      <p className="text-xs text-muted-foreground">Nothing on these screens pays an agency or moves money.</p>
      {panel}
      {view === "keys" && <Keys ctx={ctx} guard={guard} />}
      {view === "applications" && <Applications ctx={ctx} guard={guard} cancel={cancel} />}
      {view === "agencies" && <Agencies ctx={ctx} guard={guard} cancel={cancel} />}
      {view === "partnerships" && <Partnerships ctx={ctx} guard={guard} cancel={cancel} />}
      {view === "endings" && <TerminationRequests ctx={ctx} guard={guard} cancel={cancel} />}
    </section>
  );
}

function Notice({ note }: { note: ReturnType<typeof useRun>["note"] }) {
  return <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>;
}

// ── partner API keys ──
function Keys({ ctx, guard }: { ctx: Ctx; guard: Guard }) {
  const { data, reread, retry } = useList(ctx, () => partners.keys(), []);
  const { busy, note, run } = useRun(ctx, reread);
  const [secret, setSecret] = useState<string | null>(null);
  const id = useId();
  const [slug, setSlug] = useState("");
  return (
    <section aria-label="Partner API keys" className="space-y-3 text-sm">
      <form
        method="post"
        className="flex flex-wrap items-end gap-2"
        onSubmit={(e: FormEvent) => {
          e.preventDefault();
          const partner = slug.trim().toLowerCase();
          if (!partner) return;
          void run(
            () =>
              guard({ action: "partner_key.create", target: "partner_key" }, { partner_slug: partner }, (g) =>
                partners.createKey(partner, g),
              ),
            (d) => {
              setSecret(d.api_key);
              setSlug("");
              return `Key created for "${d.key.partner_slug}".`;
            },
          );
        }}
      >
        <div className="flex flex-col gap-1">
          <Label htmlFor={id}>Partner (a-z, 0-9, _ or -)</Label>
          <Input
            id={id}
            value={slug}
            maxLength={50}
            autoComplete="off"
            onChange={(e) => setSlug(e.target.value)}
          />
        </div>
        <Button type="submit" size="sm" variant="secondary" disabled={busy || !slug.trim()}>
          Create a key…
        </Button>
      </form>
      {secret && (
        <SecretLink url={secret} label="Partner API key" noun="key" onDone={() => setSecret(null)} />
      )}
      <Notice note={note} />
      {retry}
      {data && data.keys.length === 0 && <p className="text-muted-foreground">No partner keys.</p>}
      {data && data.keys.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {data.keys.map((k: PartnerKey) => (
            <li key={k.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
              <span>
                <span className="font-medium">{k.partner_slug}</span> ·{" "}
                <span className="font-mono text-xs">{k.key_prefix}…</span> ·{" "}
                {k.revoked ? "revoked" : "in use"} · made {when(k.created_at)}
                {k.last_used_at ? ` · last used ${when(k.last_used_at)}` : " · never used"}
              </span>
              {!k.revoked && (
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={busy}
                  aria-label={`Revoke ${k.key_prefix}… of ${k.partner_slug}`}
                  onClick={() =>
                    void run(
                      () =>
                        guard(
                          { action: "partner_key.revoke", target: `partner_key:${k.id}` },
                          {},
                          () => partners.revokeKey(k.id),
                          {
                            passkey: false,
                            who: `${k.key_prefix}… of "${k.partner_slug}"`,
                          },
                        ),
                      (d) => (d.changed ? "Key revoked." : "That key was already revoked."),
                    )
                  }
                >
                  Revoke…
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

// ── agency applications ──
function Applications({ ctx, guard, cancel }: { ctx: Ctx; guard: Guard; cancel: () => void }) {
  const [status, setStatus] = useState("submitted");
  const [selected, setSelected] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, reread, retry } = useList(
    ctx,
    () => partners.applications(status, offset),
    [status],
    offset,
  );
  const sid = useId();
  const pick = (id: string | null) => {
    cancel();
    setSelected(id);
  };
  return (
    <section aria-label="Agency applications" className="space-y-3 text-sm">
      <Select
        id={sid}
        label="Show"
        value={status}
        onChange={(v) => {
          setStatus(v);
          setOffset(0);
        }}
        options={[
          ["submitted", "Waiting for review"],
          ["approved", "Approved"],
          ["rejected", "Rejected"],
          ["all", "All"],
        ]}
      />
      {retry}
      {data && (
        <Pager offset={shownOffset} count={data.applications.length} total={data.total} onPage={setOffset} />
      )}
      {selected && (
        <ApplicationView
          key={selected}
          id={selected}
          ctx={ctx}
          guard={guard}
          onClose={() => pick(null)}
          onChanged={reread}
        />
      )}
      {data && data.applications.length === 0 && (
        <p className="text-muted-foreground">No applications here.</p>
      )}
      {data && data.applications.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {data.applications.map((a: AgencyApplication) => (
            <li key={a.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
              <span>
                <span className="font-medium">{a.organization_name}</span>{" "}
                <span className="text-muted-foreground">
                  {a.organization_type} · {a.country_code} · {a.review_status} · {when(a.created_at)}
                </span>
              </span>
              <Button
                size="sm"
                variant="secondary"
                aria-label={`Open ${a.organization_name}`}
                onClick={() => pick(a.id)}
              >
                Open
              </Button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function ApplicationView({
  id,
  ctx,
  guard,
  onClose,
  onChanged,
}: {
  id: string;
  ctx: Ctx;
  guard: Guard;
  onClose: () => void;
  onChanged: () => void;
}) {
  const { data, reread, retry } = useList<AgencyApplicationDetail>(ctx, () => partners.application(id), [id]);
  const { busy, note, run } = useRun(ctx, () => {
    reread();
    onChanged();
  });
  const rid = useId();
  const [reason, setReason] = useState("");
  const a = data?.application;
  return (
    <section
      aria-label={a ? a.organization_name : "Agency application"}
      className="space-y-3 rounded-md border border-border p-3"
    >
      <Button size="sm" variant="secondary" onClick={onClose}>
        Close
      </Button>
      {retry}
      <Notice note={note} />
      {a && (
        <>
          <h3 className="font-semibold">{a.organization_name}</h3>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
            <dt className="text-muted-foreground">Kind</dt>
            <dd>
              {a.organization_type} · {a.country_code}
            </dd>
            <dt className="text-muted-foreground">Representative</dt>
            <dd className="break-all">
              {a.representative_name} · {a.contact_email}
            </dd>
            <dt className="text-muted-foreground">Website</dt>
            <dd className="break-all">{a.website ?? "—"}</dd>
            <dt className="text-muted-foreground">Social</dt>
            <dd className="break-all">{a.social_links.join(" · ") || "—"}</dd>
            <dt className="text-muted-foreground">About</dt>
            <dd className="whitespace-pre-wrap">{a.description}</dd>
            <dt className="text-muted-foreground">Status</dt>
            <dd>
              {a.review_status}
              {a.rejection_reason ? ` · ${a.rejection_reason}` : ""}
            </dd>
          </dl>
          {a.review_status === "submitted" && (
            <div className="space-y-2">
              <Button
                size="sm"
                disabled={busy}
                onClick={() =>
                  void run(
                    () =>
                      guard(
                        { action: "agency.application.approve", target: `agency-application:${a.id}` },
                        {
                          email: a.contact_email.trim().toLowerCase(),
                          organization_name: a.organization_name,
                        },
                        (g) => partners.approve(a.id, g),
                      ),
                    () => "Approved: the agency exists, with no account yet.",
                  )
                }
              >
                Approve…
              </Button>
              <form
                method="post"
                className="flex flex-wrap items-end gap-2"
                onSubmit={(e) => {
                  e.preventDefault();
                  const r = oneLine(reason);
                  if (!r) return;
                  void run(
                    () =>
                      guard(
                        {
                          action: "agency.application.reject",
                          target: `agency-application:${a.id}`,
                          params: { reason: r },
                        },
                        { reason: r },
                        (g) => partners.reject(a.id, r, g),
                        { who: `"${a.organization_name}"`, always: true },
                      ),
                    () => "Rejected.",
                  ).then((ok) => ok && setReason(""));
                }}
              >
                <div className="flex flex-col gap-1">
                  <Label htmlFor={rid}>Reason for rejecting (required)</Label>
                  <Input
                    id={rid}
                    value={reason}
                    maxLength={500}
                    onChange={(e) => setReason(e.target.value)}
                  />
                </div>
                <Button type="submit" size="sm" variant="secondary" disabled={busy || !reason.trim()}>
                  Reject…
                </Button>
              </form>
            </div>
          )}
        </>
      )}
    </section>
  );
}

// ── agencies ──
const CLOSE_CAUSES: [CloseCause, string][] = [
  ["agency_request", "The agency asked"],
  ["admin_decision", "Our decision"],
  ["for_cause", "For cause"],
];

const CLASSIFIED = { real: "Real agency", test: "Test agency", none: "Not classified" };

function Agencies({ ctx, guard, cancel }: { ctx: Ctx; guard: Guard; cancel: () => void }) {
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, reread, retry } = useList(ctx, () => partners.agencies(offset), [], offset);
  const [selected, setSelected] = useState<string | null>(null);
  const current = data?.agencies.find((a) => a.id === selected) ?? null;
  const pick = (id: string | null) => {
    cancel();
    setSelected(id);
  };
  return (
    <section aria-label="Agencies" className="space-y-3 text-sm">
      {retry}
      {data && <Pager offset={shownOffset} count={data.agencies.length} onPage={setOffset} />}
      <MarginWarnings ctx={ctx} names={new Map(data?.agencies.map((a) => [a.id, a.name]) ?? [])} />
      {current && (
        <AgencyPanel
          key={current.id}
          agency={current}
          ctx={ctx}
          guard={guard}
          onClose={() => pick(null)}
          onChanged={reread}
        />
      )}
      {data && data.agencies.length === 0 && <p className="text-muted-foreground">No agencies yet.</p>}
      {data && data.agencies.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {data.agencies.map((a: Agency) => (
            <li key={a.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
              <span>
                <span className="font-medium">{a.name}</span>{" "}
                <span className="text-muted-foreground">
                  {a.country_code} · {a.status} · {CLASSIFIED[a.classification ?? "none"]} ·{" "}
                  {a.owner_account_id ? "has an owner" : `owner invitation: ${a.owner_invite ?? "none"}`}
                </span>
              </span>
              <Button
                size="sm"
                variant="secondary"
                aria-label={`Manage ${a.name}`}
                onClick={() => pick(a.id)}
              >
                Manage
              </Button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function AgencyPanel({
  agency: a,
  ctx,
  guard,
  onClose,
  onChanged,
}: {
  agency: Agency;
  ctx: Ctx;
  guard: Guard;
  onClose: () => void;
  onChanged: () => void;
}) {
  const { busy, note, run } = useRun(ctx, onChanged);
  const [link, setLink] = useState<string | null>(null);
  const ids = { cause: useId(), note: useId(), reason: useId() };
  const [reason, setReason] = useState("");
  const classify = (classification: "real" | "test") =>
    void run(
      () =>
        guard(
          { action: "agency.classify", target: `agency:${a.id}` },
          { classification },
          (g) => partners.classify(a.id, { classification, reason: reason.trim() }, g),
          { who, always: true },
        ),
      () => `Marked as a ${classification} agency.`,
    );
  const [cause, setCause] = useState<CloseCause>("agency_request");
  const [text, setText] = useState("");
  const who = `the agency "${a.name}"`;
  return (
    <section aria-label={a.name} className="space-y-3 rounded-md border border-border p-3">
      <div className="flex items-center justify-between gap-2">
        <h3 className="font-semibold">{a.name}</h3>
        <Button size="sm" variant="secondary" onClick={onClose}>
          Close panel
        </Button>
      </div>
      <p>
        {a.status} · {CLASSIFIED[a.classification ?? "none"]} · contact {a.contact_email}
        {a.owner_last_login_at ? ` · owner last signed in ${when(a.owner_last_login_at)}` : ""}
      </p>
      <Notice note={note} />
      {link && <SecretLink url={link} onDone={() => setLink(null)} />}
      {a.status === "active" && !a.owner_account_id && (
        <Button
          size="sm"
          variant="secondary"
          disabled={busy}
          onClick={() =>
            void run(
              () =>
                guard(
                  { action: "agency.owner.invite", target: `agency:${a.id}` },
                  { email: a.contact_email.trim().toLowerCase() },
                  (g) => partners.ownerInvite(a.id, g),
                  { who },
                ),
              (d) => {
                if (d.accept_url) setLink(d.accept_url);
                return `Owner invitation sent to ${a.contact_email}.`;
              },
            )
          }
        >
          {a.owner_invite === "pending" ? "Send the owner invitation again…" : "Invite the owner…"}
        </Button>
      )}
      <div className="flex flex-wrap items-end gap-2">
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.reason}>Why it is real or a test (required)</Label>
          <Input id={ids.reason} value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
        </div>
        {(["real", "test"] as const)
          .filter((c) => c !== a.classification)
          .map((c) => (
            <Button
              key={c}
              size="sm"
              variant="secondary"
              disabled={busy || !reason.trim()}
              onClick={() => classify(c)}
            >
              Mark as a {c} agency…
            </Button>
          ))}
      </div>
      <AgencyStatus agency={a} guard={guard} busy={busy} run={run} who={who} />
      <AgencyProfile agencyId={a.id} ctx={ctx} />
      <AgencyMargins agencyId={a.id} ctx={ctx} />
      {a.status !== "closed" && (
        <form
          method="post"
          className="flex flex-wrap items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            const n = text.trim();
            if (!n) return;
            void run(
              () =>
                guard(
                  { action: "agency.close", target: `agency:${a.id}` },
                  { cause },
                  (g) => partners.close(a.id, { cause, note: n }, g),
                  {
                    who,
                  },
                ),
              () => "The agency is closed.",
            );
          }}
        >
          <Select
            id={ids.cause}
            label="Why close it"
            value={cause}
            onChange={(v) => setCause(v as CloseCause)}
            options={CLOSE_CAUSES}
          />
          <div className="flex flex-col gap-1">
            <Label htmlFor={ids.note}>Note (required)</Label>
            <Input id={ids.note} value={text} maxLength={500} onChange={(e) => setText(e.target.value)} />
          </div>
          <Button type="submit" size="sm" variant="destructive" disabled={busy || !text.trim()}>
            Close the agency…
          </Button>
        </form>
      )}
      <Held agency={a} ctx={ctx} />
    </section>
  );
}

// ── held commission (0113) ──
const REFUSALS: Record<string, string> = {
  for_cause: "for-cause case: only the owner can release it",
  agency_suspended: "the agency is or was suspended: only the owner can release it",
  agency_closed: "the agency was closed: only the owner can release it",
  partnership_not_ended: "the partnership has not ended",
  not_active_at_checkout: "the partnership was not active when the donation was made",
  payment_blocked: "a dispute or refund of the donation is still open",
  nothing_left: "fully refunded, nothing left",
};
const MAX_RELEASE = 500; // per release, as the API

/** The text the passkey covers: one line per donation, sorted by id (the database builds the same from its rows). */
export const releaseDigest = (items: HeldCommission[]) =>
  sha256Hex(
    items
      .map((i) => `${i.donation_id}:${i.net_minor}`)
      .sort()
      .join("\n"),
  );

function Held({ agency: a, ctx }: { agency: Agency; ctx: Ctx }) {
  const { data, reread, retry } = useList(ctx, () => partners.held(a.id), [a.id]);
  const { busy, note, run } = useRun(ctx, reread);
  // a release always needs a passkey, also while enforcement is draft
  const { guard, panel } = useGuard({ ...ctx, enforcement: "active" });
  const id = useId();
  const [reason, setReason] = useState("");
  const groups = new Map<string, HeldCommission[]>();
  for (const item of data?.held ?? []) {
    const key = `${item.affiliation_id} ${item.currency}`;
    groups.set(key, [...(groups.get(key) ?? []), item]);
  }
  const release = (items: HeldCommission[]) =>
    void run(
      async () => {
        const body = {
          donations: items.map((i) => i.donation_id),
          net_minor: items.reduce((sum, i) => sum + i.net_minor, 0),
          currency: items[0]!.currency,
          digest: await releaseDigest(items),
          reason: reason.trim(),
        };
        return guard(
          { action: "agency.commission.release", target: `agency:${a.id}` },
          {},
          (g) => partners.release(a.id, body, g),
          { who: `the agency "${a.name}"` },
        );
      },
      (d) => `Released ${major(d.net_minor, d.currency)}. Nothing was paid.`,
    );
  return (
    <section aria-label="Held commission" className="space-y-2">
      <h4 className="font-semibold">Held commission</h4>
      {retry}
      <Notice note={note} />
      {panel}
      {data && groups.size === 0 && <p className="text-muted-foreground">Nothing is held.</p>}
      {groups.size > 0 && (
        <div className="flex flex-col gap-1">
          <Label htmlFor={id}>Reason for a release (required)</Label>
          <Input id={id} value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
        </div>
      )}
      {[...groups].map(([key, items]) => {
        const free = items.filter((i) => i.refusal === null).slice(0, MAX_RELEASE);
        const first = items[0]!;
        const total = free.reduce((sum, i) => sum + i.net_minor, 0);
        return (
          <div key={key} className="space-y-1 rounded-md border border-border p-2">
            <p>
              <span className="font-medium">{first.creator_name}</span>
              {first.ended_at ? ` · partnership ended ${when(first.ended_at)}` : ""}
            </p>
            <ul className="text-xs">
              {items.map((i) => (
                <li key={i.donation_id}>
                  {when(i.posted_at)} · {major(i.net_minor, i.currency)} · donation {i.donation_id}
                  {i.refusal && ` · cannot be released: ${REFUSALS[i.refusal] ?? i.refusal}`}
                </li>
              ))}
            </ul>
            {free.length > 0 && (
              <Button
                size="sm"
                variant="secondary"
                disabled={busy || !reason.trim()}
                onClick={() => release(free)}
              >
                Release {free.length} for {first.creator_name}, {major(total, first.currency)}…
              </Button>
            )}
          </div>
        );
      })}
    </section>
  );
}

// ── partnerships (agency affiliations) ──
const END_CAUSES: [EndCause, string][] = [
  ["creator_request", "The creator asked"],
  ["agency_request", "The agency asked"],
  ["admin_decision", "Our decision"],
  ["for_cause", "For cause"],
];

function Partnerships({ ctx, guard, cancel }: { ctx: Ctx; guard: Guard; cancel: () => void }) {
  const [state, setState] = useState("needs_admin_review");
  const [selected, setSelected] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, reread, retry } = useList(
    ctx,
    () => partners.affiliations(state, offset),
    [state],
    offset,
  );
  const sid = useId();
  const pick = (id: string | null) => {
    cancel();
    setSelected(id);
  };
  return (
    <section aria-label="Partnerships" className="space-y-3 text-sm">
      <Select
        id={sid}
        label="Show"
        value={state}
        onChange={(v) => {
          setState(v);
          setOffset(0);
        }}
        options={[
          ["needs_admin_review", "Waiting for review"],
          ["pending_identity", "Waiting for the identity check"],
          ["active", "Active"],
          ["refused", "Refused"],
          ["terminated", "Ended"],
          ["all", "All"],
        ]}
      />
      {retry}
      {data && <Pager offset={shownOffset} count={data.affiliations.length} onPage={setOffset} />}
      {selected && (
        <PartnershipView
          key={selected}
          id={selected}
          ctx={ctx}
          guard={guard}
          onClose={() => pick(null)}
          onChanged={reread}
        />
      )}
      {data && data.affiliations.length === 0 && (
        <p className="text-muted-foreground">No partnerships here.</p>
      )}
      {data && data.affiliations.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {data.affiliations.map((f: Affiliation) => (
            <li key={f.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
              <span>
                <span className="font-medium">{f.agency_name}</span> with {f.applicant_name}{" "}
                <span className="text-muted-foreground">
                  · {f.state} · match {f.match_result}
                </span>
              </span>
              <Button
                size="sm"
                variant="secondary"
                aria-label={`Open ${f.agency_name} with ${f.applicant_name}`}
                onClick={() => pick(f.id)}
              >
                Open
              </Button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function PartnershipView({
  id,
  ctx,
  guard,
  onClose,
  onChanged,
}: {
  id: string;
  ctx: Ctx;
  guard: Guard;
  onClose: () => void;
  onChanged: () => void;
}) {
  const detail = useList<AffiliationDetail>(ctx, () => partners.affiliation(id), [id]);
  const rates = useList<CommissionRates>(ctx, () => partners.rates(id), [id]);
  const { busy, note, run } = useRun(ctx, () => {
    detail.reread();
    rates.reread();
    onChanged();
  });
  const ids = { note: useId(), cause: useId(), end: useId(), rate: useId(), from: useId(), why: useId() };
  const [decisionNote, setDecisionNote] = useState("");
  const [cause, setCause] = useState<EndCause>("admin_decision");
  const [endNote, setEndNote] = useState("");
  const [rate, setRate] = useState("");
  const [from, setFrom] = useState("");
  const [why, setWhy] = useState("");
  const f = detail.data?.affiliation;
  const who = f ? `of "${f.agency_name}" with ${f.applicant_name}` : "";
  const target = `agency-affiliation:${id}`;
  return (
    <section
      aria-label={f ? `${f.agency_name} with ${f.applicant_name}` : "Partnership"}
      className="space-y-3 rounded-md border border-border p-3"
    >
      <Button size="sm" variant="secondary" onClick={onClose}>
        Close
      </Button>
      {detail.retry}
      <Notice note={note} />
      {f && (
        <>
          <p>
            <span className="font-medium">{f.agency_name}</span> with {f.applicant_name} ({f.applicant_email})
            · {f.state}
            {f.activated_at ? ` since ${when(f.activated_at)}` : ""} · match {f.match_result}
          </p>
          {f.state === "pending_identity" && (
            <div className="space-y-1">
              <Button
                size="sm"
                variant="secondary"
                disabled={busy}
                onClick={() =>
                  void run(
                    () =>
                      guard(
                        { action: "agency.affiliation.activate", target },
                        { action: "activate" },
                        (g) => partners.activate(id, g),
                        { who },
                      ),
                    () => "The partnership is active.",
                  )
                }
              >
                Activate the partnership…
              </Button>
              <p className="text-xs text-muted-foreground">
                Needs the creator&apos;s approved identity verification and the identity check against
                existing creators. The API refuses, and says why, while either is missing; nothing is
                overridden here.
              </p>
            </div>
          )}
          {f.state === "needs_admin_review" && (
            <form
              method="post"
              className="flex flex-wrap items-end gap-2"
              onSubmit={(e) => e.preventDefault()}
            >
              <div className="flex flex-col gap-1">
                <Label htmlFor={ids.note}>Note (required)</Label>
                <Input
                  id={ids.note}
                  value={decisionNote}
                  maxLength={500}
                  onChange={(e) => setDecisionNote(e.target.value)}
                />
              </div>
              {(["clear", "refuse"] as const).map((decision) => (
                <Button
                  key={decision}
                  type="button"
                  size="sm"
                  variant="secondary"
                  disabled={busy || !decisionNote.trim()}
                  onClick={() => {
                    const body = { decision, note: decisionNote.trim() };
                    void run(
                      () =>
                        guard(
                          {
                            action:
                              decision === "clear" ? "agency.affiliation.clear" : "agency.affiliation.refuse",
                            target,
                          },
                          decision === "clear" ? {} : { note: body.note },
                          (g) => partners.resolve(id, body, g),
                          { passkey: decision === "clear", who },
                        ),
                      () =>
                        decision === "clear"
                          ? "Cleared: waiting for the creator's identity check."
                          : "Refused.",
                    ).then((ok) => ok && setDecisionNote(""));
                  }}
                >
                  {decision === "clear" ? "Clear…" : "Refuse…"}
                </Button>
              ))}
            </form>
          )}
          {(f.state === "needs_admin_review" || f.state === "pending_identity") && (
            <>
              <form
                method="post"
                className="flex flex-wrap items-end gap-2"
                onSubmit={(e) => {
                  e.preventDefault();
                  const bp = Math.round(Number(rate) * 100);
                  const at = new Date(from);
                  if (
                    !Number.isInteger(bp) ||
                    bp < 1 ||
                    bp > 10000 ||
                    Number.isNaN(at.getTime()) ||
                    !why.trim()
                  )
                    return;
                  const body = { rate_bp: bp, effective_from: at.toISOString(), reason: why.trim() };
                  void run(
                    () =>
                      guard(
                        { action: "agency.commission.set", target },
                        { rate_bp: bp, effective_from: Math.floor(at.getTime() / 1000) },
                        (g) => partners.setRate(id, body, g),
                        { who },
                      ),
                    () => "Rate recorded.",
                  ).then((ok) => ok && (setRate(""), setWhy("")));
                }}
              >
                <div className="flex flex-col gap-1">
                  <Label htmlFor={ids.rate}>Commission rate (%)</Label>
                  <Input
                    id={ids.rate}
                    type="number"
                    min={0.01}
                    max={100}
                    step={0.01}
                    value={rate}
                    onChange={(e) => setRate(e.target.value)}
                  />
                </div>
                <div className="flex flex-col gap-1">
                  <Label htmlFor={ids.from}>From (your local time)</Label>
                  <Input
                    id={ids.from}
                    type="datetime-local"
                    value={from}
                    onChange={(e) => setFrom(e.target.value)}
                  />
                </div>
                <div className="flex flex-col gap-1">
                  <Label htmlFor={ids.why}>Reason (required)</Label>
                  <Input id={ids.why} value={why} maxLength={500} onChange={(e) => setWhy(e.target.value)} />
                </div>
                <Button
                  type="submit"
                  size="sm"
                  variant="secondary"
                  disabled={busy || !rate || !from || !why.trim()}
                >
                  Set the rate…
                </Button>
              </form>
              <p className="text-xs text-muted-foreground">
                A rate starts in the future only (at most a year ahead) and never changes earlier rates,
                earnings or invoices.
              </p>
            </>
          )}
          {f.state !== "refused" && f.state !== "terminated" && (
            <form
              method="post"
              className="flex flex-wrap items-end gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                const body = { cause, note: endNote.trim() || null };
                void run(
                  () =>
                    guard(
                      { action: "agency.affiliation.terminate", target },
                      { cause },
                      (g) => partners.terminate(id, body, g),
                      { who },
                    ),
                  () => "The partnership has ended.",
                );
              }}
            >
              <Select
                id={ids.cause}
                label="Why end it"
                value={cause}
                onChange={(v) => setCause(v as EndCause)}
                options={END_CAUSES}
              />
              <div className="flex flex-col gap-1">
                <Label htmlFor={ids.end}>Note (optional)</Label>
                <Input
                  id={ids.end}
                  value={endNote}
                  maxLength={500}
                  onChange={(e) => setEndNote(e.target.value)}
                />
              </div>
              <Button type="submit" size="sm" variant="destructive" disabled={busy}>
                End the partnership…
              </Button>
            </form>
          )}
          <section aria-label="Commission rates" className="space-y-1">
            <p className="font-medium">Commission rates</p>
            {rates.retry}
            {rates.data && rates.data.rates.length === 0 && (
              <p className="text-muted-foreground">No rate set.</p>
            )}
            {rates.data?.rates.map((r) => (
              <p key={r.id}>
                {r.rate_bp / 100}% from {when(r.effective_from)}
                {r.previous_rate_bp != null ? ` (was ${r.previous_rate_bp / 100}%)` : ""} · {r.reason}
              </p>
            ))}
            {rates.data && rates.data.ceiling_bp == null && (
              <p className="text-xs text-muted-foreground">
                No ceiling is set yet, so the API refuses any new rate for now.
              </p>
            )}
          </section>
          <details>
            <summary className="cursor-pointer">History ({detail.data?.events.length ?? 0})</summary>
            <ul className="mt-1 space-y-1">
              {detail.data?.events.map((ev, i) => (
                <li key={i}>
                  {when(ev.created_at)} · {ev.action}
                  {ev.note ? ` · ${ev.note}` : ""}
                </li>
              ))}
            </ul>
          </details>
        </>
      )}
    </section>
  );
}

function Select({
  id,
  label,
  value,
  onChange,
  options,
}: {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  options: [string, string][];
}) {
  return (
    <div className="flex flex-col gap-1">
      <Label htmlFor={id}>{label}</Label>
      <select
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="h-10 rounded-md border border-border bg-background px-3"
      >
        {options.map(([v, l]) => (
          <option key={v} value={v}>
            {l}
          </option>
        ))}
      </select>
    </div>
  );
}
