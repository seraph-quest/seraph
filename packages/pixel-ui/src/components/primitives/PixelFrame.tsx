import type { HTMLAttributes, ReactNode } from "react";
import { FrameVariant } from "../../types";

export interface PixelFrameProps extends HTMLAttributes<HTMLDivElement> {
  variant?: FrameVariant;
  children: ReactNode;
}

const VARIANT_CLASS: Record<FrameVariant, string> = {
  [FrameVariant.Primary]: "px-frame",
  [FrameVariant.Recessed]: "px-frame px-frame--recessed",
  [FrameVariant.Gold]: "px-frame px-frame--gold",
  [FrameVariant.Alert]: "px-frame px-frame--alert",
  [FrameVariant.Hud]: "px-frame px-frame--hud",
};

export function PixelFrame({
  variant = FrameVariant.Primary,
  className = "",
  children,
  ...rest
}: PixelFrameProps) {
  return (
    <div className={`${VARIANT_CLASS[variant]} ${className}`.trim()} {...rest}>
      {children}
    </div>
  );
}
