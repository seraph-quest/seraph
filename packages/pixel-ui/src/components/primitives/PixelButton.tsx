import type { ButtonHTMLAttributes, ReactNode } from "react";
import { ButtonVariant } from "../../types";

export interface PixelButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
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
  className = "",
  type = "button",
  children,
  ...rest
}: PixelButtonProps) {
  return (
    <button type={type} className={`${BUTTON_CLASS[variant]} ${className}`.trim()} {...rest}>
      {children}
    </button>
  );
}
