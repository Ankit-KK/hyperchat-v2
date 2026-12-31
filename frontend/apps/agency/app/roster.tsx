"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { Button } from "@hyperchat/ui";
import { useCallback, useState } from "react";
import { agency, type Agreement, type RosterCreator } from "../lib/api";
import { EndPartnership } from "./termination";
import { day, message, useRead } from "./ui";

/**
 * The agency's own creators (GET /agency/creators, 11.12), with its requests to end a partnership (0120), and its
 * agreements (GET /agency/agreements, 11.13), read only.
 * The API never gives a donation or money figure, a KYC detail or a reason, and nothing here infers one. A partnership
 * in review or refused comes with no name, and none is shown.
 */
export const PAGE = 50;
/** The API gives at most this many requests, newest first, and does not say that it left some out. */
const REQUESTS_LIMIT = 100;
const ONBOARDING: Record<string, string> = {
  applied: "waiting for HyperChat's review",
  declined: "application declined",
  onboarding: "approved, not live yet",
  active: "live",
  inactive: "not active",
};
const PARTNERSHIP: Record<string, string> = {
  pending: "partnership pending",
  active: "partnership active",
  closed: "partnership closed",
  terminated: "partnership ended",
};
const NO_NAME = "Name not shown";
/** Basis points as a percentage. A rate that is not there is said in words, never shown as 0. */
const percent = (bp: number) => `${bp / 100}%`;

/** The rows say which page they are: after a failed read the last page stays on screen, under its own numbers. */
export const at = <T extends object>(offset: number, read: Promise<ApiResult<T>>) =>
  read.then((r): ApiResult<T & { offset: number }> => (r.ok ? { ...r, data: { ...r.data, offset } } : r));

/** `total` where the API gives one; without it the caller says whether there are more. */
export function Pages({
  offset,
  count,
  total,
  more = total !== undefined && offset + count < total,
  onPage,
}: {
  offset: number;
  count: number;
  total?: number;
  more?: boolean;
  onPage: (offset: number) => void;
}) {
  if (!more && offset === 0) return null;
  const of = total === undefined ? "" : ` of ${total}`;
  return (
    <div className="flex items-center gap-2 text-sm">
      <Button size="sm" variant="secondary" disabled={offset === 0} onClick={() => onPage(offset - PAGE)}>
        Previous
      </Button>
      <span>{count ? `${offset + 1} to ${offset + count}${of}` : `none${of} on this page`}</span>
      <Button size="sm" variant="secondary" disabled={!more} onClick={() => onPage(offset + PAGE)}>
        Next
      </Button>
    </div>
  );
}

export function Creators({ signedOut }: { signedOut: () => void }) {
  const [offset, setOffset] = useState(0);
  const load = useCallback(() => at(offset, agency.creators(PAGE, offset)), [offset]);
  const { data, failed, reload } = useRead(load, signedOut);
  const requests = useRead(agency.terminationRequests, signedOut);
  return (
    <section aria-labelledby="creators-heading" className="space-y-3">
      <h2 id="creators-heading" className="text-lg font-semibold">
        Your creators
      </h2>
      {message(failed)}
      {failed && (
        <Button size="sm" variant="secondary" onClick={reload}>
          Try again
        </Button>
      )}
      {!failed && requests.failed && (
        <div className="space-y-2">
          <p>Your requests to end a partnership could not be loaded.</p>
          <Button size="sm" variant="secondary" onClick={requests.reload}>
            Load the requests again
          </Button>
        </div>
      )}
      {requests.data && requests.data.requests.length >= REQUESTS_LIMIT && (
        <p className="text-sm text-muted-foreground">
          At most your newest {REQUESTS_LIMIT} requests to end a partnership are shown here. An older one may
          be missing beside its creator.
        </p>
      )}
      {data && data.total === 0 && <p className="text-muted-foreground">No creator has joined yet.</p>}
      <ul className="divide-y divide-border rounded-md border border-border text-sm">
        {data?.creators.map((c: RosterCreator) => (
          <li key={c.invitation_id} className="space-y-1 px-3 py-2">
            <p className="font-medium">{c.display_name ?? NO_NAME}</p>
            <p className="text-muted-foreground">
              {PARTNERSHIP[c.partnership] ?? c.partnership}
              {c.onboarding ? ` · ${ONBOARDING[c.onboarding] ?? c.onboarding}` : ""}
              {` · joined ${day(c.joined_at)}`}
              {c.ended_at ? ` · ended ${day(c.ended_at)}` : ""}
            </p>
            {requests.data && (c.partnership === "pending" || c.partnership === "active") && (
              <EndPartnership
                invitationId={c.invitation_id}
                who={c.display_name ?? `the creator who joined ${day(c.joined_at)}`}
                latest={requests.data.requests.find((r) => r.invitation_id === c.invitation_id)}
                onChanged={() => {
                  requests.reload();
                  reload();
                }}
                signedOut={signedOut}
              />
            )}
          </li>
        ))}
      </ul>
      {data && (
        <Pages offset={data.offset} count={data.creators.length} total={data.total} onPage={setOffset} />
      )}
    </section>
  );
}

export function Agreements({ signedOut }: { signedOut: () => void }) {
  const [offset, setOffset] = useState(0);
  const load = useCallback(() => at(offset, agency.agreements(PAGE, offset)), [offset]);
  const { data, failed, reload } = useRead(load, signedOut);
  return (
    <section aria-labelledby="agreements-heading" className="space-y-3">
      <h2 id="agreements-heading" className="text-lg font-semibold">
        Agreements and commission rates
      </h2>
      {message(failed)}
      {failed && (
        <Button size="sm" variant="secondary" onClick={reload}>
          Try again
        </Button>
      )}
      {data && data.total === 0 && <p className="text-muted-foreground">No agreements yet.</p>}
      <ul className="space-y-3 text-sm">
        {data?.agreements.map((a: Agreement) => (
          <li key={a.invitation_id} className="space-y-1 rounded-md border border-border p-3">
            <p className="font-medium">{a.display_name ?? NO_NAME}</p>
            <p>
              {PARTNERSHIP[a.partnership] ?? a.partnership}
              {a.ended_at ? ` · ended ${day(a.ended_at)}` : ""}
            </p>
            <p>Commission rate in force: {a.rate.current_bp == null ? "none" : percent(a.rate.current_bp)}</p>
            {a.rate.schedule.length > 0 && (
              <ul className="text-muted-foreground">
                {a.rate.schedule.map((s) => (
                  <li key={s.effective_from}>
                    {percent(s.rate_bp)} from {day(s.effective_from)}
                  </li>
                ))}
              </ul>
            )}
            <p className="break-all text-xs text-muted-foreground">
              Agreement {a.agreement.version}, accepted {day(a.agreement.accepted_at)} · text SHA-256{" "}
              {a.agreement.sha256}
            </p>
          </li>
        ))}
      </ul>
      {data && (
        <Pages offset={data.offset} count={data.agreements.length} total={data.total} onPage={setOffset} />
      )}
    </section>
  );
}
