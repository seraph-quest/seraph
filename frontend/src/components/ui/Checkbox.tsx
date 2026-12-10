import type { ComponentPropsWithRef } from "react";
import { cx } from "./cx";
import "./ui.css";

export type CheckboxProps = Omit<ComponentPropsWithRef<"input">, "type">;

/**
 * A native checkbox drawn the kit way. It has no visible label of its own:
 * give it a <label> or an aria-label that names what it checks.
 */
export function Checkbox({ className, ...rest }: CheckboxProps) {
  return <input type="checkbox" className={cx("ui-check", className)} {...rest} />;
}
