import { useState, type FormEvent } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  SchemaFieldGroup,
  SchemaFieldInput,
  type ConnectionTestReceipt,
  type SchemaFieldSpec,
} from "../types";
import { PixelBadge, PixelButton, PixelFrame } from "./primitives";

export interface SchemaConfigFormProps {
  title?: string;
  description?: string;
  fields: SchemaFieldSpec[];
  initialValues?: Record<string, string | boolean>;
  submitLabel?: string;
  busy?: boolean;
  onSubmit: (values: Record<string, string | boolean>) => Promise<void> | void;
  onTestConnection?: (values: Record<string, string | boolean>) => Promise<ConnectionTestReceipt>;
  testId?: string;
}

export const STORED_SECRET_SENTINEL = "__SERAPH_STORED_SECRET__";

function isValidHttpUrl(raw: string): boolean {
  try {
    const parsed = new URL(raw);
    if (parsed.username || parsed.password) return false;
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

function isSecretField(field: SchemaFieldSpec): boolean {
  return Boolean(field.sensitive || field.input === SchemaFieldInput.Password);
}

export function SchemaConfigForm({
  title,
  description,
  fields,
  initialValues,
  submitLabel = "Save",
  busy = false,
  onSubmit,
  onTestConnection,
  testId = "schema-config-form",
}: SchemaConfigFormProps) {
  const [values, setValues] = useState<Record<string, string | boolean>>(() => {
    const seed: Record<string, string | boolean> = {};
    for (const field of fields) {
      const existing = initialValues?.[field.key];
      if (field.input === SchemaFieldInput.Checkbox) {
        seed[field.key] = Boolean(existing);
      } else if (isSecretField(field) && existing === STORED_SECRET_SENTINEL) {
        seed[field.key] = "";
      } else {
        seed[field.key] = typeof existing === "string" ? existing : "";
      }
    }
    return seed;
  });
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testReceipt, setTestReceipt] = useState<ConnectionTestReceipt | null>(null);

  const updateFieldValue = (key: string, nextVal: string | boolean) => {
    setValues((prev) => ({ ...prev, [key]: nextVal }));
    setTestReceipt(null);
    setSubmitError(null);
  };

  const dataFields = fields.filter((f) => (f.group ?? SchemaFieldGroup.Data) === SchemaFieldGroup.Data);
  const optionFields = fields.filter((f) => f.group === SchemaFieldGroup.Options);

  const validate = (): boolean => {
    const errors: Record<string, string> = {};
    for (const field of fields) {
      const raw = values[field.key];
      const str = typeof raw === "string" ? (isSecretField(field) ? raw : raw.trim()) : "";
      const hasSecretAlready = Boolean(isSecretField(field) && field.hasStoredSecret);
      if (field.required && field.input !== SchemaFieldInput.Checkbox && !str && !hasSecretAlready) {
        errors[field.key] = `${field.label} is required.`;
        continue;
      }
      if (isSecretField(field) && str === STORED_SECRET_SENTINEL) {
        errors[field.key] = `${field.label} cannot use the reserved placeholder value.`;
        continue;
      }
      if (field.input === SchemaFieldInput.Url && str && !isValidHttpUrl(str)) {
        errors[field.key] = `${field.label} must be a valid http(s) URL.`;
      }
    }
    setFieldErrors(errors);
    return Object.keys(errors).length === 0;
  };

  const buildPayload = (): Record<string, string | boolean> => {
    const out: Record<string, string | boolean> = {};
    for (const field of fields) {
      const raw = values[field.key];
      if (field.input === SchemaFieldInput.Checkbox) {
        out[field.key] = Boolean(raw);
      } else {
        const str = typeof raw === "string" ? (isSecretField(field) ? raw : raw.trim()) : "";
        if (isSecretField(field) && field.hasStoredSecret && !str) {
          continue;
        }
        out[field.key] = str;
      }
    }
    return out;
  };

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!validate()) return;
    setSaving(true);
    setSubmitError(null);
    try {
      await onSubmit(buildPayload());
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    if (!onTestConnection) return;
    if (!validate()) return;
    setTesting(true);
    setTestReceipt(null);
    try {
      const receipt = await onTestConnection(buildPayload());
      setTestReceipt(receipt);
    } catch (err) {
      setTestReceipt({ ok: false, message: String(err) });
    } finally {
      setTesting(false);
    }
  };

  const renderField = (field: SchemaFieldSpec) => {
    const error = fieldErrors[field.key];
    const current = values[field.key];
    if (field.input === SchemaFieldInput.Checkbox) {
      return (
        <div key={field.key} className="px-sidebar-stack" data-testid={`schema-field-${field.key}`}>
          <label className="px-row-gap">
            <input
              type="checkbox"
              aria-label={field.label}
              checked={Boolean(current)}
              disabled={busy || saving || testing}
              onChange={(e) => updateFieldValue(field.key, e.target.checked)}
            />
            <span>{field.label}</span>
          </label>
          {field.help_md ? <div className="px-muted">{field.help_md}</div> : null}
          {error ? <div className="px-muted" role="alert">{error}</div> : null}
        </div>
      );
    }

    const secret = isSecretField(field);
    const inputType = secret
      ? "password"
      : field.input === SchemaFieldInput.Url
        ? "url"
        : "text";
    const placeholder = secret && field.hasStoredSecret
      ? "Stored secret — leave blank to keep"
      : field.placeholder ?? "";

    return (
      <div key={field.key} className="px-sidebar-stack" data-testid={`schema-field-${field.key}`}>
        <label className="px-form-row">
          <span className="px-muted">
            {field.label}
            {field.required ? " *" : ""}
          </span>
          {field.input === SchemaFieldInput.Select ? (
            <select
              className="px-input"
              aria-label={field.label}
              value={typeof current === "string" ? current : ""}
              disabled={busy || saving || testing}
              onChange={(e) => updateFieldValue(field.key, e.target.value)}
            >
              <option value="">Select…</option>
              {(field.options ?? []).map((opt) => (
                <option key={opt} value={opt}>{opt}</option>
              ))}
            </select>
          ) : (
            <input
              className="px-input"
              type={inputType}
              aria-label={field.label}
              placeholder={placeholder}
              value={typeof current === "string" ? current : ""}
              disabled={busy || saving || testing}
              onChange={(e) => updateFieldValue(field.key, e.target.value)}
            />
          )}
        </label>
        {field.help_md ? <div className="px-muted">{field.help_md}</div> : null}
        {error ? <div className="px-muted" role="alert">{error}</div> : null}
      </div>
    );
  };

  return (
    <PixelFrame variant={FrameVariant.Recessed} className="px-editor-card" data-testid={testId}>
      <form className="px-sidebar-stack" onSubmit={(e) => void handleSubmit(e)} noValidate>
        {title ? <strong>{title}</strong> : null}
        {description ? <div className="px-muted">{description}</div> : null}

        {dataFields.length > 0 ? (
          <div className="px-sidebar-stack" data-testid="schema-group-data">
            <div className="px-label">Connection &amp; Auth</div>
            {dataFields.map(renderField)}
          </div>
        ) : null}

        {optionFields.length > 0 ? (
          <div className="px-sidebar-stack" data-testid="schema-group-options">
            <div className="px-label">Preferences</div>
            {optionFields.map(renderField)}
          </div>
        ) : null}

        {submitError ? (
          <div className="px-muted" role="alert" data-testid="schema-submit-error">
            {submitError}
          </div>
        ) : null}

        {testReceipt ? (
          <div className="px-row-gap" data-testid="schema-test-receipt">
            <PixelBadge tone={testReceipt.ok ? BadgeTone.Ready : BadgeTone.Blocked}>
              {testReceipt.ok ? "Connected" : "Failed"}
            </PixelBadge>
            <span className="px-muted">
              {testReceipt.message}
              {typeof testReceipt.latency_ms === "number" ? ` (${testReceipt.latency_ms}ms)` : ""}
            </span>
          </div>
        ) : null}

        <div className="px-row-gap">
          <PixelButton type="submit" variant={ButtonVariant.Primary} disabled={busy || saving || testing}>
            <span>{saving ? "Saving…" : submitLabel}</span>
          </PixelButton>
          {onTestConnection ? (
            <PixelButton
              type="button"
              variant={ButtonVariant.Secondary}
              disabled={busy || saving || testing}
              onClick={() => void handleTest()}
            >
              <span>{testing ? "Testing…" : "Test Connection"}</span>
            </PixelButton>
          ) : null}
        </div>
      </form>
    </PixelFrame>
  );
}
