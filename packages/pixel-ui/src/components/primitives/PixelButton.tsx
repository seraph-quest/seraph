import type { ButtonHTMLAttributes, ReactNode } from "react";
import { ButtonVariant } from "../../types";

export interface PixelButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  compact?: boolean;
  children: ReactNode;
}

const BUTTON_CLASS: Record<ButtonVariant, string> = {
  [ButtonVariant.Primary]: "px-btn px-btn--primary",
  [ButtonVariant.Secondary]: "px-btn",
  [ButtonVariant.Danger]: "px-btn px-btn--danger",
  [ButtonVariant.Ghost]: "px-btn px-btn--ghost",
};

export function PixelButton({
  variant = ButtonVariant.Secondary,
  compact = false,
  className = "",
  type = "button",
  children,
  ...rest
}: PixelButtonProps) {
  const classes = [BUTTON_CLASS[variant], compact ? "px-btn--compact" : "", className]
    .filter(Boolean)
    .join(" ");
  return (
    <button type={type} className={classes} {...rest}>
      {children}
    </button>
  );
}
