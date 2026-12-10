import type { HTMLAttributes, ReactNode } from "react";
import { cx } from "./cx";
import "./ui.css";

/** good: ready or done; info: working; warn: needs you; bad: blocked or failed; off: not set up or turned off. */
export type Tone = "good" | "info" | "warn" | "bad" | "off";

/** A small coloured dot. Decorative: the words next to it carry the state. */
export function ToneDot({ tone, className }: { tone: Tone; className?: string }) {
  return <span aria-hidden="true" data-tone={tone} className={cx("ui-dot", `ui-dot--${tone}`, className)} />;
}

export interface PillProps extends Omit<HTMLAttributes<HTMLSpanElement>, "children"> {
  tone: Tone;
  /** The state in a word or two. Always shown: colour is never the only signal. */
  children: ReactNode;
}

export function Pill({ tone, children, className, ...rest }: PillProps) {
  return (
    <span className={cx("ui-pill", `ui-pill--${tone}`, className)} data-tone={tone} {...rest}>
      <span aria-hidden="true" className={cx("ui-dot", `ui-dot--${tone}`)} />
      {children}
    </span>
  );
}
