import { useState, type HTMLAttributes, type ReactNode, type Ref } from "react";
import { cx } from "./cx";
import "./ui.css";

export interface FoldProps extends Omit<HTMLAttributes<HTMLDetailsElement>, "onToggle" | "title"> {
  /** The words on the toggle. */
  summary: ReactNode;
  /** Controlled open state. Leave it out to let the fold keep its own. */
  open?: boolean;
  /** Initial state when uncontrolled. Closed by default. */
  defaultOpen?: boolean;
  /** Called with the requested state on every toggle, including the browser's own (find in page). */
  onOpenChange?: (open: boolean) => void;
  /** Mount the content on first open and keep it mounted, so nothing inside fetches until then. */
  lazy?: boolean;
  /** Draw a hairline frame around the fold. */
  framed?: boolean;
  /** Accessible name for the toggle, when several folds share the same words. */
  summaryLabel?: string;
  summaryRef?: Ref<HTMLElement>;
  bodyClassName?: string;
}

/** A closed disclosure on <details>/<summary>: keyboard and screen readers get the native behaviour. */
export function Fold({
  summary, open, defaultOpen = false, onOpenChange, lazy = false, framed = false,
  summaryLabel, summaryRef, bodyClassName, className, children, ...rest
}: FoldProps) {
  const controlled = open !== undefined;
  const [ownOpen, setOwnOpen] = useState(defaultOpen);
  const isOpen = controlled ? open : ownOpen;
  const [everOpen, setEverOpen] = useState(isOpen);
  if (isOpen && !everOpen) setEverOpen(true);
  const request = (next: boolean) => {
    if (!controlled) setOwnOpen(next);
    onOpenChange?.(next);
  };
  return (
    <details
      {...rest}
      open={isOpen}
      className={cx("ui-fold", framed && "ui-fold--framed", className)}
      // The browser can open it on its own (find in page); keep the state in step.
      onToggle={(event) => { if (event.currentTarget.open !== isOpen) request(event.currentTarget.open); }}
    >
      <summary
        ref={summaryRef}
        className="ui-fold-summary"
        aria-label={summaryLabel}
        onClick={(event) => {
          event.preventDefault();
          request(!isOpen);
        }}
      >
        {summary}
      </summary>
      {!lazy || isOpen || everOpen ? <div className={cx("ui-fold-body", bodyClassName)}>{children}</div> : null}
    </details>
  );
}
