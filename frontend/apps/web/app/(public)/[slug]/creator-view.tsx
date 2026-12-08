import { accentColor, formatAmount, imageSrc, type Creator, type Goal, type Pricing } from "./creator";
import { KIND_LABELS, kindsFor, minimumFor } from "./kinds";
import { CreatorScene } from "./creator-scene";

type Props = { creator: Creator; pricing: Pricing | null; goal: Goal | null };

/**
 * The public creator page body. Pure: page.tsx loads the data, tests render this from fixtures.
 * Layout: the website's "Creator Edition" (hyperchat-frontend prototypes/donation-experience/demos/creator-edition at
 * 57a072f119) as one scene across the screen (owner's layout brief, 2026-12-08): see CreatorScene and globals.css.
 * There is no tagline field in V2, so the prototype's tagline line is left out.
 */
export function CreatorView({ creator, pricing, goal }: Props) {
  const accent = accentColor(creator.brand_color);
  const background = imageSrc(creator.background_url);
  const profile = imageSrc(creator.brand_logo_url);
  const identity = (
    <div className="flex items-center gap-3 lg:gap-4">
      <div
        className="size-10 shrink-0 overflow-hidden rounded-full border-2 bg-muted sm:size-14 lg:size-16"
        style={{ borderColor: accent }}
      >
        {profile ? (
          // eslint-disable-next-line @next/next/no-img-element -- remote creator images; width/height prevent layout shift
          <img src={profile} alt="" width={256} height={256} className="size-full object-cover" />
        ) : (
          <span
            data-testid="profile-placeholder"
            aria-hidden="true"
            className="flex size-full items-center justify-center font-display text-xl text-foreground sm:text-2xl"
          >
            {creator.name.trim().charAt(0).toUpperCase()}
          </span>
        )}
      </div>
      <div className="min-w-0">
        {/* Phones: the identity row is also the form's heading ("Send to {name}", one row instead of two). */}
        <p className="hidden text-sm text-muted-foreground phone:block">Send to</p>
        <h1 className="break-words font-display text-[clamp(1.625rem,4.2vw,3.75rem)] leading-none">
          {creator.name}
        </h1>
      </div>
    </div>
  );
  // Secondary: the goal and the full price list (the form already shows the selected kind's minimum). Roomy screens:
  // one compact strip under the preview; without a goal the prices take the full width.
  const more = (
    <div
      className={`grid items-start gap-4 ${goal && pricing ? "roomy:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]" : ""}`}
    >
      {goal && <GoalCard goal={goal} accent={accent} />}
      {pricing && <PricingCard pricing={pricing} creator={creator} />}
    </div>
  );
  return (
    <main className="hc-creator">
      <CreatorScene
        creator={creator}
        pricing={pricing}
        accent={accent}
        background={background}
        identity={identity}
        more={more}
      />
    </main>
  );
}

function GoalCard({ goal, accent }: { goal: Goal; accent: string }) {
  const progress = goal.progress_inr ?? 0;
  const target = goal.target_amount_inr;
  const percent = target ? Math.min(100, Math.round((progress / target) * 100)) : null;
  return (
    <section aria-labelledby="goal-heading" className="rounded-[10px] border border-border/70 p-4">
      <h2 id="goal-heading" className="text-lg">
        {goal.name || "Stream goal"}
      </h2>
      <p className="mt-2 text-sm text-muted-foreground">
        {formatAmount(progress, "INR")}
        {target ? ` of ${formatAmount(target, "INR")}` : " raised"}
      </p>
      {percent !== null && (
        <div
          role="progressbar"
          aria-labelledby="goal-heading"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
          className="mt-3 h-2 overflow-hidden rounded-full bg-muted"
        >
          <div className="h-full rounded-full" style={{ width: `${percent}%`, backgroundColor: accent }} />
        </div>
      )}
    </section>
  );
}

function PricingCard({ pricing, creator }: { pricing: Pricing; creator: Creator }) {
  // The kinds the form offers, from the same switches (kindsFor), so the card never lists what cannot be sent.
  const rows: [string, number][] = kindsFor(creator).flatMap((kind): [string, number][] => [
    [KIND_LABELS[kind], minimumFor(pricing, kind)],
    ...(kind === "text" && pricing.tts_enabled && creator.tts_enabled
      ? [["Text-to-speech", pricing.min_tts] as [string, number]]
      : []),
  ]);
  return (
    <section aria-labelledby="pricing-heading" className="rounded-[10px] border border-border/70 p-4">
      {/* Phones: collapsed behind a disclosure (the form shows the chosen kind's minimum); the list follows the
          <details> and is hidden while it is closed. Roomy screens: a plain heading and the list open, in columns.
          One list, and only one of the two headings is displayed at a time. */}
      <h2 id="pricing-heading" className="mb-2 text-lg phone:hidden">
        Interactions start at
      </h2>
      <details className="group roomy:hidden">
        <summary className="flex min-h-11 cursor-pointer list-none items-center justify-between gap-3 [&::-webkit-details-marker]:hidden">
          <h2 className="text-lg">Interactions start at</h2>
          <span aria-hidden="true" className="text-muted-foreground group-open:rotate-45">
            +
          </span>
        </summary>
      </details>
      <dl className="grid grid-cols-[repeat(auto-fill,minmax(10.5rem,1fr))] gap-x-4 gap-y-1 text-sm phone:mt-2 phone:[details:not([open])+&]:hidden">
        {rows.map(([label, amount]) => (
          <div key={label} className="flex justify-between gap-2 border-b border-border/40 py-1">
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="tabular-nums">{formatAmount(amount, pricing.currency)}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
