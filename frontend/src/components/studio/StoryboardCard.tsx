"use client";

import { Clapperboard, FlaskConical, Play } from "lucide-react";
import { useState } from "react";

import { Button, Card, cx } from "@/components/ui";
import { aspectClass } from "@/components/video-bits";
import { api } from "@/lib/api";
import type { Video } from "@/lib/types";

const usd = (n: number) => `$${n.toFixed(2)}`;

/** Every shot, and the exact price to animate them. Nothing more is spent until one of these buttons is pressed. */
export function StoryboardCard({
  video,
  busy,
  canApprove,
  onRun,
}: {
  video: Video;
  busy: string;
  canApprove: boolean;
  onRun: (label: string, fn: () => Promise<Video>) => void;
}) {
  const quote = video.quote;
  const options = quote?.options ?? [];
  const [picked, setPicked] = useState<string | null>(null);
  const option = options.find((o) => o.model === picked) ?? options.find((o) => o.recommended) ?? options[0];
  const scenes = video.scenes ?? [];
  const overLimit = !!quote && !!option && quote.spentUsd + option.usd > quote.limitUsd;

  return (
    <Card className="space-y-5">
      <div>
        <h3 className="text-lg font-semibold tracking-tight">Storyboard: {scenes.length} shots</h3>
        <p className="mt-1 text-sm text-mute">
          Check the look and the story. To change a shot, ask Lumen or edit it below. Nothing more is spent until you approve.
        </p>
      </div>

      <div className="grid max-h-[32rem] grid-cols-2 gap-3 overflow-y-auto sm:grid-cols-3 lg:grid-cols-4">
        {scenes.map((s) => (
          <figure key={s.id} className="min-w-0">
            <div className={cx("relative overflow-hidden rounded-xl bg-white/[0.04]", aspectClass(video.aspectRatio))}>
              {s.clipUrl ? (
                <video src={s.clipUrl} poster={s.keyframeUrl} controls playsInline className="size-full object-cover" />
              ) : (
                // eslint-disable-next-line @next/next/no-img-element
                s.keyframeUrl && <img src={s.keyframeUrl} alt={s.shot} className="size-full object-cover" />
              )}
              <span className="absolute left-2 top-2 rounded-full bg-black/60 px-2 py-0.5 text-[11px] font-semibold text-white">
                {s.idx + 1} · {(s.effectiveMs / 1000).toFixed(1)}s
              </span>
            </div>
            <figcaption className="mt-1.5 space-y-0.5 text-xs leading-snug text-mute">
              {s.lines.length > 0 ? (
                s.lines.map((l, i) => (
                  <p key={i}>
                    <span className="font-medium text-ink">{l.speaker === "NARRATOR" ? "Narrator" : l.speaker}:</span> {l.text}
                  </p>
                ))
              ) : (
                <p>{s.narration || s.shot}</p>
              )}
            </figcaption>
          </figure>
        ))}
      </div>

      {canApprove && option && quote && (
        <div className="space-y-4 border-t border-white/[0.06] pt-5">
          <p className="text-sm">
            Animate {quote.shots} shots. Spent so far: {usd(quote.spentUsd)}. Your limit per video: {usd(quote.limitUsd)}.
          </p>
          <div className="space-y-2" role="radiogroup" aria-label="Video model">
            {options.map((o) => (
              <label
                key={o.model}
                className={cx(
                  "flex cursor-pointer items-start gap-3 rounded-2xl border p-3 text-sm transition",
                  o.model === option.model ? "border-accent/50 bg-accent/[0.06]" : "border-white/[0.07] hover:border-white/20",
                )}
              >
                <input type="radio" name="model" className="mt-1" checked={o.model === option.model} onChange={() => setPicked(o.model)} />
                <span className="min-w-0 flex-1">
                  <span className="font-medium">{o.name}</span>
                  {o.recommended && <span className="ml-2 text-xs text-accent">Recommended</span>}
                  <span className="mt-0.5 line-clamp-2 block text-xs text-mute">{o.about}</span>
                </span>
                <span className="font-semibold tabular-nums">{usd(o.usd)}</span>
              </label>
            ))}
          </div>
          {overLimit && (
            <p className="text-sm text-bad">
              This goes over your {usd(quote.limitUsd)} limit. Pick a cheaper model or ask Lumen to raise the limit.
            </p>
          )}
          <div className="flex flex-wrap gap-2">
            <Button
              variant="primary"
              disabled={overLimit || !!busy}
              loading={busy === "animate"}
              onClick={() => onRun("animate", () => api.approveVideo(video.id, { action: "animate", model: option.model, usd: option.usd }))}
            >
              <Play className="size-4" /> Animate for {usd(option.usd)}
            </Button>
            {option.testClipUsd !== null && (
              <Button
                disabled={!!busy}
                loading={busy === "test"}
                onClick={() => onRun("test", () => api.approveVideo(video.id, { action: "test", model: option.model }))}
              >
                <FlaskConical className="size-4" /> Test one shot for {usd(option.testClipUsd)}
              </Button>
            )}
            <Button
              disabled={!!busy}
              loading={busy === "stills"}
              onClick={() =>
                confirm("Shots without a clip will be still images, so the video will look like a slideshow. Continue?") &&
                onRun("stills", () => api.approveVideo(video.id, { action: "stills" }))
              }
            >
              <Clapperboard className="size-4" /> Finish without animation
            </Button>
          </div>
        </div>
      )}
      {canApprove && !option && (
        <p className="text-sm text-mute">Prices aren&apos;t available right now. Ask Lumen for the animation price in a few minutes.</p>
      )}
    </Card>
  );
}
