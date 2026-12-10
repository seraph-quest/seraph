import { createContext, useContext, useId, type ComponentPropsWithRef, type ReactNode } from "react";
import { cx } from "./cx";
import "./ui.css";

interface FieldContextValue {
  id: string;
  describedBy?: string;
  invalid: boolean;
}

const FieldContext = createContext<FieldContextValue | null>(null);

export interface FieldProps {
  /** The visible label, tied to the control with a real <label htmlFor>. */
  label: ReactNode;
  /** One line under the control saying what to enter. */
  help?: ReactNode;
  /** What is wrong with the value. Marks the control aria-invalid. */
  error?: ReactNode;
  /** The control's DOM id. Generated when absent. */
  id?: string;
  /** Keep the label for screen readers only, where the surrounding layout already says what the control is. */
  hideLabel?: boolean;
  className?: string;
  /** The kit Input, Select or Textarea (it may sit inside a layout row). */
  children: ReactNode;
}

/** A label, one control, and optional help and error text, wired together for assistive technology. */
export function Field({ label, help, error, id, hideLabel = false, className, children }: FieldProps) {
  const generated = useId();
  const controlId = id ?? `field-${generated.replace(/[^A-Za-z0-9_-]/g, "")}`;
  const helpId = help ? `${controlId}-help` : undefined;
  const errorId = error ? `${controlId}-error` : undefined;
  const describedBy = cx(errorId, helpId) || undefined;
  return (
    <div className={cx("ui-field", Boolean(error) && "ui-field--invalid", className)}>
      <label htmlFor={controlId} className={hideLabel ? "ui-visually-hidden" : "ui-field-label"}>{label}</label>
      <FieldContext.Provider value={{ id: controlId, describedBy, invalid: Boolean(error) }}>{children}</FieldContext.Provider>
      {help ? <p id={helpId} className="ui-field-help">{help}</p> : null}
      {error ? <p id={errorId} className="ui-field-error">{error}</p> : null}
    </div>
  );
}

/** Inside a Field the control takes the Field's id, help and error; outside one it keeps its own. */
function useFieldControl(id: string | undefined, describedBy: string | undefined) {
  const field = useContext(FieldContext);
  return {
    id: field?.id ?? id,
    describedBy: cx(field?.describedBy, describedBy) || undefined,
    invalid: field?.invalid ?? false,
  };
}

export type InputProps = ComponentPropsWithRef<"input">;

export function Input({ id, className, "aria-describedby": describedBy, "aria-invalid": ariaInvalid, ...rest }: InputProps) {
  const field = useFieldControl(id, describedBy);
  return <input id={field.id} aria-describedby={field.describedBy} aria-invalid={field.invalid || ariaInvalid} className={cx("ui-control", className)} {...rest} />;
}

export type SelectProps = ComponentPropsWithRef<"select">;

export function Select({ id, className, "aria-describedby": describedBy, "aria-invalid": ariaInvalid, ...rest }: SelectProps) {
  const field = useFieldControl(id, describedBy);
  return <select id={field.id} aria-describedby={field.describedBy} aria-invalid={field.invalid || ariaInvalid} className={cx("ui-control", "ui-control--select", className)} {...rest} />;
}

export type TextareaProps = ComponentPropsWithRef<"textarea">;

export function Textarea({ id, className, "aria-describedby": describedBy, "aria-invalid": ariaInvalid, ...rest }: TextareaProps) {
  const field = useFieldControl(id, describedBy);
  return <textarea id={field.id} aria-describedby={field.describedBy} aria-invalid={field.invalid || ariaInvalid} className={cx("ui-control", "ui-control--textarea", className)} {...rest} />;
}
