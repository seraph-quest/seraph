import type { ReactNode } from "react";
import { Button } from "./Button";
import { cx } from "./cx";
import "./ui.css";

export type LoadStatus = "loading" | "empty" | "error" | "ready";

export interface LoadStateProps {
  state: LoadStatus;
  /** The quiet line while loading. */
  loading?: ReactNode;
  /** Drawn when the read succeeded with nothing in it, usually a kit EmptyState. */
  empty?: ReactNode;
  /** A plain sentence saying what did not load. */
  error?: ReactNode;
  /** Offers a Try again button in the error state. */
  onRetry?: () => void;
  retryLabel?: string;
  retryDisabled?: boolean;
  className?: string;
  /** The content, drawn only when ready. */
  children?: ReactNode;
}

/**
 * The four states of anything that is read: loading, empty, error (with Try
 * again) and ready. Loading is a polite status; an error is an alert, read
 * out at once. It draws what it is told; it never waits on a timer.
 */
export function LoadState({
  state, loading = "Loading…", empty, error = "This didn't load.", onRetry, retryLabel = "Try again", retryDisabled, className, children,
}: LoadStateProps) {
  switch (state) {
    case "loading":
      return <p className={cx("ui-load", "ui-load--loading", className)} role="status">{loading}</p>;
    case "empty":
      return <>{empty ?? <p className={cx("ui-load", "ui-load--empty", className)}>Nothing here yet.</p>}</>;
    case "error":
      return (
        <div className={cx("ui-load", "ui-load--error", className)}>
          <p className="ui-load-message" role="alert">{error}</p>
          {onRetry ? <Button size="compact" onClick={onRetry} disabled={retryDisabled}>{retryLabel}</Button> : null}
        </div>
      );
    case "ready":
      return <>{children}</>;
  }
}
