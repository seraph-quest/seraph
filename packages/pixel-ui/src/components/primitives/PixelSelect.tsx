import { forwardRef, type SelectHTMLAttributes } from "react";

export interface PixelSelectProps extends SelectHTMLAttributes<HTMLSelectElement> {
  compact?: boolean;
}

export const PixelSelect = forwardRef<HTMLSelectElement, PixelSelectProps>(function PixelSelect(
  { className = "", compact = false, children, ...rest },
  ref,
) {
  const classes = ["px-select", compact ? "px-select--compact" : "", className].filter(Boolean).join(" ");
  return (
    <select ref={ref} className={classes} {...rest}>
      {children}
    </select>
  );
});
