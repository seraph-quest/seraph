import type { ReactNode } from "react";
import { BadgeTone } from "../../types";

export interface PixelBadgeProps {
  tone?: BadgeTone;
  children: ReactNode;
  className?: string;
  title?: string;
}

const TONE_CLASS: Record<BadgeTone, string> = {
  [BadgeTone.Ready]: "px-badge px-badge--ready",
  [BadgeTone.Working]: "px-badge px-badge--working",
  [BadgeTone.NeedsYou]: "px-badge px-badge--needs_you",
  [BadgeTone.Blocked]: "px-badge px-badge--blocked",
  [BadgeTone.Off]: "px-badge px-badge--off",
};

export function PixelBadge({
  tone = BadgeTone.Off,
  children,
  className = "",
  title,
}: PixelBadgeProps) {
  return (
    <span className={`${TONE_CLASS[tone]} ${className}`.trim()} title={title}>
      <span className="px-badge-dot" aria-hidden="true" />
      <span>{children}</span>
    </span>
  );
}
