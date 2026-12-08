import { accentColor, formatAmount, imageSrc, type Creator, type Goal, type Pricing } from "./creator";
import { kindsFor, minimumFor, type Kind } from "./kinds";
import { DonatePanel } from "./donate-panel";

type Props = { creator: Creator; pricing: Pricing | null; goal: Goal | null };

/**
 * The public creator page body. Pure: page.tsx loads the data, tests render this from fixtures.
 * Layout: the website's "Creator Edition" (hyperchat-frontend prototypes/donation-experience/demos/creator-edition at
 * 57a072f119, owner-approved direction 2026-12-08): the creator on the left, "Send an interaction" on the right, so
 * the form is on the first screen on desktop. On phones: a compact name row, then the form, then the rest.
 * There is no tagline field in V2, so the prototype's tagline line is left out.
 */
export function CreatorView({ creator, pricing, goal }: Props) {
  const accent = accentColor(creator.brand_color);
  const background = imageSrc(creator.background_url);
  const profile = imageSrc(creator.brand_logo_url);
  return (
    <main className="mx-auto max-w-6xl px-4 pb-16 sm:px-6">
      <div className="hc-creator-spread mt-5 grid items-start gap-6 lg:mt-10 lg:gap-x-14 lg:gap-y-8">
        <div className="[grid-area:id] flex items-center gap-4 border-b border-border/60 pb-4 lg:border-0 lg:pb-0">
          <div
            className="size-14 shrink-0 overflow-hidden rounded-full border-2 bg-muted sm:size-20 lg:size-24"
            style={{ borderColor: accent }}
          >
            {profile ? (
              // eslint-disable-next-line @next/next/no-img-element -- remote creator images; width/height prevent layout shift
              <img src={profile} alt="" width={256} height={256} className="size-full object-cover" />
            ) : (
              <span
                data-testid="profile-placeholder"
                aria-hidden="true"
                className="flex size-full items-center justify-center font-display text-3xl text-foreground"
              >
                {creator.name.trim().charAt(0).toUpperCase()}
              </span>
            )}
          </div>
          <h1 className="min-w-0 break-words font-display text-[clamp(2rem,6vw,4.75rem)] leading-[0.98]">
            {creator.name}
          </h1>
        </div>

        <section
          aria-labelledby="send-heading"
          className="[grid-area:send] min-w-0 rounded-[10px] border border-border/70 bg-muted/60 p-5 sm:p-8 lg:sticky lg:top-6"
        >
          <h2 id="send-heading" className="text-[clamp(1.5rem,3vw,2.25rem)] leading-tight">
            Send an interaction
          </h2>
          <p className="mt-2 text-sm text-muted-foreground">
            It appears live on {creator.name}&apos;s stream.
          </p>
          <DonatePanel creator={creator} pricing={pricing} accent={accent} />
        </section>

        <div className="[grid-area:more] min-w-0 space-y-6">
          {/* No picture: no empty box; the page goes straight to the goal and the prices. */}
          {background && (
            <div className="aspect-video w-full overflow-hidden rounded-[10px] bg-muted">
              {/* eslint-disable-next-line @next/next/no-img-element -- as above */}
              <img
                src={background}
                alt=""
                width={1920}
                height={1080}
                fetchPriority="high"
                className="size-full object-cover"
              />
            </div>
          )}
          {/* items-start: each card keeps its own height (the goal is short beside the price list). */}
          <div className="grid items-start gap-6 sm:grid-cols-2">
            {goal && <GoalCard goal={goal} accent={accent} />}
            {pricing && <PricingCard pricing={pricing} creator={creator} />}
          </div>
        </div>
      </div>
    </main>
  );
}

function GoalCard({ goal, accent }: { goal: Goal; accent: string }) {
  const progress = goal.progress_inr ?? 0;
  const target = goal.target_amount_inr;
  const percent = target ? Math.min(100, Math.round((progress / target) * 100)) : null;
  return (
    <section aria-labelledby="goal-heading" className="rounded-[10px] border border-border/70 p-5">
      <h2 id="goal-heading" className="text-xl">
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

const CARD_LABELS: Record<Kind, string> = {
  text: "Text message",
  voice: "Voice message",
  media: "Image or GIF",
  hypersound: "HyperSound",
  ai_sfx: "AI sound effect",
  ai_music: "AI music",
};

function PricingCard({ pricing, creator }: { pricing: Pricing; creator: Creator }) {
  // The kinds the form offers, from the same switches (kindsFor), so the card never lists what cannot be sent.
  const rows: [string, number][] = kindsFor(creator).flatMap((kind): [string, number][] => [
    [CARD_LABELS[kind], minimumFor(pricing, kind)],
    ...(kind === "text" && pricing.tts_enabled && creator.tts_enabled
      ? [["Text-to-speech", pricing.min_tts] as [string, number]]
      : []),
  ]);
  return (
    <section aria-labelledby="pricing-heading" className="rounded-[10px] border border-border/70 p-5">
      <h2 id="pricing-heading" className="text-xl">
        Interactions start at
      </h2>
      <dl className="mt-3 grid grid-cols-[1fr_auto] gap-x-4 gap-y-2 text-sm">
        {rows.map(([label, amount]) => (
          <div key={label} className="contents">
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="text-right">{formatAmount(amount, pricing.currency)}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
