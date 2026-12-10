import type { HTMLAttributes, ReactNode } from "react";
import { cx } from "./cx";
import type { CardElement, HeadingLevel } from "./Card";
import "./ui.css";

export interface EmptyStateProps extends Omit<HTMLAttributes<HTMLElement>, "title"> {
  as?: CardElement;
  /** One line: what is (not) here. */
  title: ReactNode;
  titleLevel?: HeadingLevel;
  /** What will appear here, and when. */
  children?: ReactNode;
  /** The one action that creates what belongs here, usually a kit Button. */
  action?: ReactNode;
  /** A quiet line after the action, such as another way onward. */
  hint?: ReactNode;
}

export function EmptyState({ as: Tag = "div", title, titleLevel = 3, children, action, hint, className, ...rest }: EmptyStateProps) {
  const Heading = `h${titleLevel}` as "h2" | "h3" | "h4";
  return (
    <Tag className={cx("ui-empty", className)} {...rest}>
      <Heading className="ui-empty-title">{title}</Heading>
      {children ? <div className="ui-empty-body">{children}</div> : null}
      {action ? <div className="ui-empty-action">{action}</div> : null}
      {hint ? <p className="ui-empty-hint">{hint}</p> : null}
    </Tag>
  );
}
