import type { HTMLAttributes, ReactNode } from "react";
import { cx } from "./cx";
import "./ui.css";

export type CardElement = "div" | "section" | "article";
export type HeadingLevel = 2 | 3 | 4;

export interface CardProps extends Omit<HTMLAttributes<HTMLElement>, "title"> {
  /** The element drawn. Give a section or article an aria-label so it is named. */
  as?: CardElement;
  /** Drawn as a heading at titleLevel. */
  title?: ReactNode;
  titleLevel?: HeadingLevel;
  /** Controls placed beside the title. */
  actions?: ReactNode;
  /** Tighter padding, for cards stacked in a list. */
  compact?: boolean;
}

export function Card({ as: Tag = "div", title, titleLevel = 3, actions, compact = false, className, children, ...rest }: CardProps) {
  const Heading = `h${titleLevel}` as "h2" | "h3" | "h4";
  return (
    <Tag className={cx("ui-card", compact && "ui-card--compact", className)} {...rest}>
      {title || actions ? (
        <div className="ui-card-head">
          {title ? <Heading className="ui-card-title">{title}</Heading> : null}
          {actions ? <div className="ui-card-actions">{actions}</div> : null}
        </div>
      ) : null}
      {children}
    </Tag>
  );
}
