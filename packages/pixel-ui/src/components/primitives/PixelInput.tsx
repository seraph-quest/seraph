import { forwardRef, type InputHTMLAttributes } from "react";

export type PixelInputProps = InputHTMLAttributes<HTMLInputElement>;

export const PixelInput = forwardRef<HTMLInputElement, PixelInputProps>(function PixelInput(
  { className = "", type = "text", ...rest },
  ref,
) {
  return <input ref={ref} type={type} className={`px-input ${className}`.trim()} {...rest} />;
});
