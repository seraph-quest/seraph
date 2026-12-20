import type { ComponentPropsWithRef } from "react";
import { cx } from "./cx";
import "./ui.css";

export type ButtonVariant = "primary" | "secondary" | "quiet" | "danger";
export type ButtonSize = "default" | "compact";

export interface ButtonStyle {
  /** primary: the one main action; secondary (default): every other action;
   * quiet: a low-key action beside a stronger one; danger: removes or stops something. */
  variant?: ButtonVariant;
  size?: ButtonSize;
  /** A button whose only content is a symbol. Give it an aria-label. */
  iconOnly?: boolean;
  className?: string;
}

/**
 * The kit's button classes, for a control that must stay a plain <button>
 * drawn by another component (for example one that only accepts a className).
 */
export function buttonClassName({ variant = "secondary", size = "default", iconOnly = false, className }: ButtonStyle = {}): string {
  return cx("ui-button", `ui-button--${variant}`, size === "compact" && "ui-button--compact", iconOnly && "ui-button--icon", className);
}

export type ButtonProps = Omit<ComponentPropsWithRef<"button">, "className"> & ButtonStyle;

/** One way to draw a button. It is type="button" unless told otherwise, so it never submits a form by accident. */
export function Button({ variant, size, iconOnly, className, type = "button", ...rest }: ButtonProps) {
  return <button type={type} className={buttonClassName({ variant, size, iconOnly, className })} {...rest} />;
}
