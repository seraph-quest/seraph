/**
 * Optional observer and channel adapters (#1209, design #1026 §2).
 *
 * `/api/runtime/status` reports `adapter_runtime`: each optional adapter is
 * `active`, `inactive` (an operator choice: no consent, or a profile without
 * its bundle) or `degraded` (a fault, with the fix). These are `required:
 * false`, so they never raise the cockpit-wide interface banner; Settings
 * lists the ones that are not active. Only bounded strings pass.
 */
export type AdapterState = "active" | "inactive" | "degraded" | "unmanaged";
export interface AdapterStatus {
  adapter: string;
  domain: string;
  label: string;
  state: AdapterState;
  reason: string | null;
  recovery: string | null;
}
export interface AdapterRuntime { managed: boolean; degraded: boolean; adapters: AdapterStatus[]; }

const STATES: readonly string[] = ["active", "inactive", "degraded", "unmanaged"];
const CODE = /^[A-Za-z0-9_.:-]{1,96}$/;
const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const bounded = (value: unknown, max: number): string | null =>
  typeof value === "string" && value.length > 0 && value.length <= max ? value : null;

/** The adapter block of a runtime status body, or `null` when it is missing or malformed. */
export function normalizeAdapterRuntime(value: unknown): AdapterRuntime | null {
  if (!record(value) || typeof value.managed !== "boolean" || !Array.isArray(value.adapters)) return null;
  const adapters: AdapterStatus[] = [];
  for (const item of value.adapters.slice(0, 16)) {
    if (!record(item)) return null;
    const adapter = bounded(item.adapter, 64), domain = bounded(item.domain, 64), label = bounded(item.label, 120);
    const reason = item.reason === null ? null : bounded(item.reason, 96);
    if (!adapter || !CODE.test(adapter) || !domain || !CODE.test(domain) || !label
      || typeof item.state !== "string" || !STATES.includes(item.state)
      || (item.reason !== null && (!reason || !CODE.test(reason)))) return null;
    adapters.push({ adapter, domain, label, state: item.state as AdapterState, reason,
      recovery: item.recovery === null ? null : bounded(item.recovery, 600) });
  }
  return { managed: value.managed, degraded: value.degraded === true, adapters };
}

/** Operator-facing line for one adapter. */
export function adapterLabel(item: AdapterStatus): string {
  return `${item.label}: ${item.state}${item.reason ? ` · ${item.reason}` : ""}`;
}
