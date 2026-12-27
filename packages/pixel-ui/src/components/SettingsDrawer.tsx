import { useCallback, useEffect, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  SettingsSection,
  type ActionApprovalCardPayload,
  type ActionApprovalDecisionOptions,
  type AuditEventItem,
  type EffectiveGrantItem,
  type PairedDeviceItem,
  type PendingApprovalItem,
  type VaultKeyItem,
} from "../types";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  humanizeModelProfile,
  humanizeProviderPolicy,
  humanizeReadinessReason,
} from "../lib/humanErrors";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon, PixelTabs } from "./primitives";
import { AccountRecoverySection } from "./AccountRecoverySection";
import { ActionApprovalCard } from "./ActionApprovalCard";
import { CheckupPanel } from "./CheckupPanel";
import { ConnectorsTab } from "./ConnectorsTab";
import { DedicatedBrowserProfileCard } from "./DedicatedBrowserProfileCard";
import { DesktopControlLaneCard } from "./DesktopControlLaneCard";
import { DeviceMeshGrid } from "./DeviceMeshGrid";
import { AddCapabilityWizard } from "./AddCapabilityWizard";
import { DevicePairingCards } from "./DevicePairingCards";
import { ExtensionsTab } from "./ExtensionsTab";
import { LocalModelPackCard } from "./LocalModelPackCard";
import { ModelConfigSection } from "./ModelConfigSection";

export interface SettingsDrawerProps {
  bridge: SeraphHostBridge;
  open: boolean;
  section: SettingsSection;
  focusTarget?: string | null;
  onSectionChange: (section: SettingsSection, focusTarget?: string | null) => void;
  onClose: () => void;
  onOpenSetup?: () => void;
  onOpenArmory?: () => void;
  onOpenProtectedReview?: (approval: PendingApprovalItem) => void;
  onOwnershipRevoked?: () => void;
}

const DRAWER_TABS = [
  { id: SettingsSection.General, label: "General", icon: <PixelIcon name={PixelIconName.Settings} /> },
  { id: SettingsSection.Model, label: "Model", icon: <PixelIcon name={PixelIconName.Spark} /> },
  { id: SettingsSection.Connectors, label: "Connectors", icon: <PixelIcon name={PixelIconName.Plug} /> },
  { id: SettingsSection.Extensions, label: "Extensions", icon: <PixelIcon name={PixelIconName.Armory} /> },
  { id: SettingsSection.Checkup, label: "Checkup", icon: <PixelIcon name={PixelIconName.Check} /> },
  { id: SettingsSection.Security, label: "Security", icon: <PixelIcon name={PixelIconName.Shield} /> },
  { id: SettingsSection.Audit, label: "Audit", icon: <PixelIcon name={PixelIconName.Codex} /> },
  { id: SettingsSection.Grants, label: "Grants", icon: <PixelIcon name={PixelIconName.Check} /> },
  { id: SettingsSection.Devices, label: "Devices", icon: <PixelIcon name={PixelIconName.Plug} /> },
];

export function resolveKnownSettingsDrawerTab(section?: SettingsSection | string | null): SettingsSection | null {
  switch (section) {
    case SettingsSection.Model:
    case "near-slots":
    case "artifacts":
      return SettingsSection.Model;
    case SettingsSection.Connectors:
    case SettingsSection.Forgejo:
    case SettingsSection.Integrations:
    case "accounts":
    case "calendar":
    case "mail":
    case "gmail":
    case "github":
    case "telegram":
      return SettingsSection.Connectors;
    case SettingsSection.Extensions:
    case "skills":
    case "discover":
      return SettingsSection.Extensions;
    case SettingsSection.Checkup:
    case "diagnostics":
      return SettingsSection.Checkup;
    case SettingsSection.Security:
    case SettingsSection.Policies:
    case "account-recovery":
      return SettingsSection.Security;
    case SettingsSection.Audit:
      return SettingsSection.Audit;
    case SettingsSection.Grants:
      return SettingsSection.Grants;
    case SettingsSection.Devices:
    case "native":
      return SettingsSection.Devices;
    case SettingsSection.General:
    case SettingsSection.Mcp:
      return SettingsSection.General;
    default:
      return null;
  }
}

export function normalizeSettingsDrawerTab(section?: SettingsSection | string): SettingsSection {
  return resolveKnownSettingsDrawerTab(section) ?? SettingsSection.General;
}

function makeIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `rev-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

async function readErrorMessage(resp: Response, fallback: string): Promise<string> {
  try {
    const body = (await resp.json()) as { detail?: unknown; message?: unknown };
    if (typeof body.detail === "string" && body.detail.trim()) return body.detail;
    if (typeof body.message === "string" && body.message.trim()) return body.message;
    if (body.detail && typeof body.detail === "object") {
      const code = (body.detail as { code?: unknown }).code;
      if (typeof code === "string" && code.trim()) return `${fallback} (${code})`;
    }
  } catch {
    // Ignore non-JSON error bodies.
  }
  return `${fallback} (HTTP ${resp.status})`;
}

export function SettingsDrawer({
  bridge,
  open,
  section,
  focusTarget,
  onSectionChange,
  onClose,
  onOpenSetup,
  onOpenArmory,
  onOpenProtectedReview,
  onOwnershipRevoked,
}: SettingsDrawerProps) {
  const activeTab = normalizeSettingsDrawerTab(section);
  const [internalFocus, setInternalFocus] = useState<string | null>(focusTarget ?? null);
  const prevFocusPropRef = useRef<string | null | undefined>(focusTarget);
  useEffect(() => {
    if (prevFocusPropRef.current !== focusTarget) {
      prevFocusPropRef.current = focusTarget;
      setInternalFocus(focusTarget ?? null);
    }
  }, [focusTarget]);
  const effectiveFocusTarget = focusTarget ?? internalFocus;
  const [mobileLocked, setMobileLocked] = useState<boolean | null>(() =>
    bridge.getMobilePairingStatus ? null : false,
  );
  useEffect(() => {
    setMobileLocked(bridge.getMobilePairingStatus ? null : false);
  }, [bridge]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);

  // General policies
  const [interruptionMode, setInterruptionMode] = useState("balanced");
  const [toolPolicyMode, setToolPolicyMode] = useState("balanced");
  const [approvalMode, setApprovalMode] = useState("high_risk");
  const [mcpPolicyMode, setMcpPolicyMode] = useState("approval");

  // Security
  const [pendingApprovals, setPendingApprovals] = useState<PendingApprovalItem[]>([]);
  const [vaultKeys, setVaultKeys] = useState<VaultKeyItem[]>([]);

  // Audit
  const [auditEvents, setAuditEvents] = useState<AuditEventItem[]>([]);

  // Grants
  const [grants, setGrants] = useState<EffectiveGrantItem[]>([]);
  const [grantsTruncated, setGrantsTruncated] = useState(false);
  const [grantsUnavailable, setGrantsUnavailable] = useState<string[]>([]);

  // Devices
  const [devices, setDevices] = useState<PairedDeviceItem[]>([]);
  const [addCapabilityOpen, setAddCapabilityOpen] = useState(false);

  // Model (read-only ADR-035 / ADR-040 status)
  const [modelStatus, setModelStatus] = useState<{
    ready: boolean;
    modelLabel: string;
    providerPolicy: string;
    configuredProfile: string;
    reasons: string[];
  } | null>(null);
  const loadSeqRef = useRef(0);
  const drawerBodyRef = useRef<HTMLDivElement | null>(null);

  const loadTab = useCallback(
    async (tab: SettingsSection) => {
      const seq = ++loadSeqRef.current;
      const isCurrent = () => seq === loadSeqRef.current;
      setLoading(true);
      setError(null);
      try {
        const paired = await isMobilePairingActive(bridge);
        if (!isCurrent()) return;
        setMobileLocked(paired);
        if (paired) {
          return;
        }
        if (
          tab === SettingsSection.Checkup
          || tab === SettingsSection.Connectors
          || tab === SettingsSection.Extensions
        ) {
          return;
        }
        if (tab === SettingsSection.Model) {
          setModelStatus(null);
          const resp = await bridge.apiFetch("/api/runtime/status", { cache: "no-store" });
          if (!isCurrent()) return;
          if (!resp.ok) {
            setError(await readErrorMessage(resp, "Failed to load model route status"));
            return;
          }
          const data = (await resp.json()) as {
            effective_runtime?: {
              inference_ready?: boolean;
              model_label?: string;
              model?: string;
              configured_model?: string;
              active_provider_policy?: string;
              configured_profile?: string;
              inference_readiness?: {
                status?: string;
                reasons?: string[];
              };
            };
          };
          const eff = data.effective_runtime ?? {};
          const ready =
            eff.inference_ready === true && eff.inference_readiness?.status === "ready";
          setModelStatus({
            ready,
            modelLabel:
              eff.model_label
              || eff.model
              || eff.configured_model
              || "Not configured",
            providerPolicy: eff.active_provider_policy || "No active provider",
            configuredProfile: eff.configured_profile || "none",
            reasons: Array.isArray(eff.inference_readiness?.reasons)
              ? eff.inference_readiness.reasons.map(String)
              : [],
          });
          return;
        }
        if (tab === SettingsSection.General) {
          const results = await Promise.allSettled([
            bridge.apiFetch("/api/settings/interruption-mode", { cache: "no-store" }),
            bridge.apiFetch("/api/settings/tool-policy-mode", { cache: "no-store" }),
            bridge.apiFetch("/api/settings/approval-mode", { cache: "no-store" }),
            bridge.apiFetch("/api/settings/mcp-policy-mode", { cache: "no-store" }),
          ]);
          if (!isCurrent()) return;
          const [intRes, toolRes, appRes, mcpRes] = results;
          const anyOk = results.some((r) => r.status === "fulfilled" && r.value.ok);
          if (!anyOk) {
            const unauthorized = results.some(
              (r) => r.status === "fulfilled" && (r.value.status === 401 || r.value.status === 403),
            );
            setError(unauthorized ? "Operator sign-in required to load settings." : "Failed to load policy settings.");
            return;
          }
          if (intRes.status === "fulfilled" && intRes.value.ok) {
            const data = (await intRes.value.json()) as { mode?: string };
            if (isCurrent() && typeof data.mode === "string") setInterruptionMode(data.mode);
          }
          if (toolRes.status === "fulfilled" && toolRes.value.ok) {
            const data = (await toolRes.value.json()) as { mode?: string };
            if (isCurrent() && typeof data.mode === "string") setToolPolicyMode(data.mode);
          }
          if (appRes.status === "fulfilled" && appRes.value.ok) {
            const data = (await appRes.value.json()) as { mode?: string };
            if (isCurrent() && typeof data.mode === "string") setApprovalMode(data.mode);
          }
          if (mcpRes.status === "fulfilled" && mcpRes.value.ok) {
            const data = (await mcpRes.value.json()) as { mode?: string };
            if (isCurrent() && typeof data.mode === "string") setMcpPolicyMode(data.mode);
          }
          return;
        }
        if (tab === SettingsSection.Security) {
          const [appRes, vaultRes] = await Promise.allSettled([
            bridge.apiFetch("/api/approvals/pending?limit=20", { cache: "no-store" }),
            bridge.apiFetch("/api/vault/keys", { cache: "no-store" }),
          ]);
          if (!isCurrent()) return;
          const errors: string[] = [];
          if (appRes.status === "fulfilled") {
            if (appRes.value.ok) {
              const data: unknown = await appRes.value.json();
              if (isCurrent()) setPendingApprovals(Array.isArray(data) ? (data as PendingApprovalItem[]) : []);
            } else {
              errors.push(await readErrorMessage(appRes.value, "Failed to load pending approvals"));
            }
          } else {
            errors.push("Failed to load pending approvals.");
          }
          if (vaultRes.status === "fulfilled") {
            if (vaultRes.value.ok) {
              const data: unknown = await vaultRes.value.json();
              if (isCurrent() && Array.isArray(data)) {
                setVaultKeys(
                  data.map((entry) =>
                    typeof entry === "string"
                      ? { key: entry }
                      : (entry as VaultKeyItem),
                  ),
                );
              }
            } else {
              errors.push(await readErrorMessage(vaultRes.value, "Failed to load vault keys"));
            }
          } else {
            errors.push("Failed to load vault keys.");
          }
          if (isCurrent() && errors.length > 0) {
            setError(errors.join(" "));
          }
          return;
        }
        if (tab === SettingsSection.Audit) {
          const resp = await bridge.apiFetch("/api/audit/events?limit=25", { cache: "no-store" });
          if (!isCurrent()) return;
          if (!resp.ok) {
            const msg = await readErrorMessage(resp, "Failed to load audit events");
            if (isCurrent()) setError(msg);
            return;
          }
          const data: unknown = await resp.json();
          if (isCurrent()) setAuditEvents(Array.isArray(data) ? (data as AuditEventItem[]) : []);
          return;
        }
        if (tab === SettingsSection.Grants) {
          const resp = await bridge.apiFetch("/api/extensions/effective-grants", { cache: "no-store" });
          if (!isCurrent()) return;
          if (!resp.ok) {
            const msg = await readErrorMessage(resp, "Failed to load effective grants");
            if (isCurrent()) setError(msg);
            return;
          }
          const data = (await resp.json()) as {
            grants?: EffectiveGrantItem[];
            truncated?: boolean;
            unavailable?: string[];
          };
          if (!isCurrent()) return;
          setGrants(Array.isArray(data.grants) ? data.grants : []);
          setGrantsTruncated(Boolean(data.truncated));
          setGrantsUnavailable(Array.isArray(data.unavailable) ? data.unavailable.map(String) : []);
          return;
        }
        if (tab === SettingsSection.Devices) {
          const [phoneRes, daemonRes, nodesRes] = await Promise.allSettled([
            bridge.apiFetch("/api/nodes/pairings/coach-phone", { cache: "no-store" }),
            bridge.apiFetch("/api/nodes/pairings/desktop-daemon", { cache: "no-store" }),
            bridge.apiFetch("/api/nodes/pairings", { cache: "no-store" }),
          ]);
          if (!isCurrent()) return;
          const collected: PairedDeviceItem[] = [];
          if (phoneRes.status === "fulfilled" && phoneRes.value.ok) {
            const data = (await phoneRes.value.json()) as { pairings?: Array<Record<string, unknown>> };
            for (const row of data.pairings ?? []) {
              const id = String(row.pairing_id ?? row.id ?? "");
              if (!id) continue;
              collected.push({
                id,
                kind: "coach_phone",
                label: String(row.label ?? "iPhone"),
                state: row.revoked ? "revoked" : "paired",
                detail: String(row.device_id ?? ""),
              });
            }
          }
          if (daemonRes.status === "fulfilled" && daemonRes.value.ok) {
            const data = (await daemonRes.value.json()) as { pairings?: Array<Record<string, unknown>> };
            for (const row of data.pairings ?? []) {
              const id = String(row.pairing_id ?? row.device_id ?? "desktop-daemon");
              collected.push({
                id,
                kind: "desktop_daemon",
                label: String(row.label ?? "Mac Desktop Daemon"),
                state: row.revoked ? "revoked" : "paired",
                detail: String(row.device_id ?? ""),
              });
            }
          }
          if (nodesRes.status === "fulfilled" && nodesRes.value.ok) {
            const data = (await nodesRes.value.json()) as { pairings?: Array<Record<string, unknown>> };
            for (const row of data.pairings ?? []) {
              const id = String(row.reference ?? row.name ?? "");
              if (!id) continue;
              collected.push({
                id,
                kind: "node",
                label: String(row.name ?? row.reference ?? "Node"),
                state: String(row.pairing_state ?? (row.paired ? "paired" : "unpaired")),
                detail: String(row.adapter_kind ?? ""),
              });
            }
          }
          if (!isCurrent()) return;
          setDevices(collected);
          if (
            [phoneRes, daemonRes, nodesRes].every(
              (r) => r.status === "rejected" || !r.value.ok,
            )
          ) {
            setError("Failed to load paired devices.");
          }
        }
      } catch {
        if (isCurrent()) setError("Failed to load settings data due to a network error.");
      } finally {
        if (isCurrent()) setLoading(false);
      }
    },
    [bridge],
  );

  useEffect(() => {
    if (!open) {
      loadSeqRef.current += 1;
      setMobileLocked(bridge.getMobilePairingStatus ? null : false);
      return;
    }
    setStatusMessage(null);
    void loadTab(activeTab);
    return () => {
      loadSeqRef.current += 1;
    };
  }, [open, activeTab, loadTab, bridge]);

  useEffect(() => {
    if (!open) return;
    if (drawerBodyRef.current) {
      drawerBodyRef.current.scrollTop = 0;
    }
  }, [open, activeTab]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  const updatePolicy = async (path: string, mode: string, label: string, setter: (v: string) => void) => {
    setBusyKey(path);
    setError(null);
    setStatusMessage(null);
    try {
      const resp = await bridge.apiFetch(path, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      });
      if (!resp.ok) {
        setError(await readErrorMessage(resp, `Failed to update ${label}`));
        return;
      }
      setter(mode);
      setStatusMessage(`Updated ${label} to ${mode}.`);
    } catch {
      setError(`Failed to update ${label} due to a network error.`);
    } finally {
      setBusyKey(null);
    }
  };

  const handleApprovalDecision = async (
    approvalId: string,
    action: "approve" | "deny",
    expectedPayloadDigest?: string,
    options?: ActionApprovalDecisionOptions,
  ) => {
    setBusyKey(`approval:${approvalId}`);
    setError(null);
    setStatusMessage(null);
    try {
      const requestBody: Record<string, unknown> = {};
      if (action === "approve") {
        if (expectedPayloadDigest) {
          requestBody.payload_digest = expectedPayloadDigest;
        }
        if (options?.activateSessionGrant) {
          requestBody.activate_session_grant = true;
          if (options.allowedActions && options.allowedActions.length > 0) {
            requestBody.allowed_actions = options.allowedActions;
          }
          if (options.noteVaultRoot?.trim()) {
            requestBody.note_vault_root = options.noteVaultRoot.trim();
          }
        }
      }
      const resp = await bridge.apiFetch(`/api/approvals/${encodeURIComponent(approvalId)}/${action}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(requestBody),
      });
      if (!resp.ok) {
        setError(await readErrorMessage(resp, `Failed to ${action} approval`));
        return;
      }
      setStatusMessage(`Approval ${action === "approve" ? "approved" : "denied"}.`);
      await loadTab(SettingsSection.Security);
    } catch {
      setError(`Failed to ${action} approval due to a network error.`);
    } finally {
      setBusyKey(null);
    }
  };

  const handleDeleteVaultKey = async (key: string) => {
    setBusyKey(`vault:${key}`);
    setError(null);
    setStatusMessage(null);
    try {
      const resp = await bridge.apiFetch(`/api/vault/keys/${encodeURIComponent(key)}`, {
        method: "DELETE",
      });
      if (!resp.ok) {
        setError(await readErrorMessage(resp, `Failed to delete vault key '${key}'`));
        return;
      }
      setStatusMessage(`Deleted vault key '${key}'.`);
      await loadTab(SettingsSection.Security);
    } catch {
      setError(`Failed to delete vault key '${key}'.`);
    } finally {
      setBusyKey(null);
    }
  };

  const handleRevokeGrant = async (grant: EffectiveGrantItem) => {
    setBusyKey(`grant:${grant.grant_id}`);
    setError(null);
    setStatusMessage(null);
    try {
      const resp = await bridge.apiFetch("/api/extensions/effective-grants/revoke", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          grant_id: grant.grant_id,
          expected_revision: grant.revision ?? 0,
          idempotency_key: makeIdempotencyKey(),
        }),
      });
      if (!resp.ok) {
        setError(await readErrorMessage(resp, "Failed to revoke grant"));
        return;
      }
      setStatusMessage(`Revoked grant '${grant.label ?? grant.title ?? grant.grant_id}'.`);
      await loadTab(SettingsSection.Grants);
    } catch {
      setError("Failed to revoke grant due to a network error.");
    } finally {
      setBusyKey(null);
    }
  };

  const handleRevokeDevice = async (device: PairedDeviceItem) => {
    setBusyKey(`device:${device.kind}:${device.id}`);
    setError(null);
    setStatusMessage(null);
    try {
      const path =
        device.kind === "coach_phone"
          ? `/api/nodes/pairings/coach-phone/${encodeURIComponent(device.id)}/revoke`
          : "/api/nodes/pairings/desktop-daemon/revoke";
      const resp = await bridge.apiFetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (!resp.ok) {
        setError(await readErrorMessage(resp, `Failed to revoke '${device.label}'`));
        return;
      }
      setStatusMessage(`Revoked '${device.label}'.`);
      await loadTab(SettingsSection.Devices);
    } catch {
      setError(`Failed to revoke '${device.label}' due to a network error.`);
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <div
      className="px-drawer-backdrop"
      data-testid="settings-drawer-backdrop"
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          onClose();
        }
      }}
    >
      <PixelFrame
        variant={FrameVariant.Gold}
        className="px-drawer-panel px-drawer-panel--settings"
        role="dialog"
        aria-modal="true"
        aria-label="Settings"
        data-testid="settings-drawer"
      >
        <div className="px-drawer-header">
          <div className="px-row-between">
            <h2 className="px-title">Settings & Security Console</h2>
            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Ghost}
                disabled={mobileLocked !== false || loading}
                onClick={() => void loadTab(activeTab)}
              >
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Refresh</span>
              </PixelButton>
              <PixelButton variant={ButtonVariant.Secondary} onClick={onClose}>
                <PixelIcon name={PixelIconName.Close} />
                <span>Close</span>
              </PixelButton>
            </div>
          </div>
          <PixelTabs
            tabs={DRAWER_TABS}
            active={activeTab}
            onSelect={(next) => {
              setInternalFocus(null);
              onSectionChange(next, null);
            }}
            ariaLabel="Settings Sections"
          />
        </div>

        <div className="px-drawer-body" ref={drawerBodyRef}>
          {statusMessage ? <div className="px-muted">{statusMessage}</div> : null}
          {error ? (
            <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
              <div className="px-muted">{error}</div>
            </PixelFrame>
          ) : null}

          {mobileLocked === null ? (
            <div className="px-muted" data-testid="settings-checking-device">
              Checking device access…
            </div>
          ) : mobileLocked === true ? (
            <PixelFrame className="px-editor-card" data-testid="settings-mobile-lockout">
              <div className="px-muted">
                Admin settings, audit logs, grants, and device revocation are restricted to desktop/web while mobile pairing is active.
              </div>
            </PixelFrame>
          ) : activeTab === SettingsSection.Connectors ? (
            <ConnectorsTab
              bridge={bridge}
              focusTarget={effectiveFocusTarget}
              onOpenAccountRecovery={() => {
                setInternalFocus("account-recovery");
                onSectionChange(SettingsSection.Security, "account-recovery");
              }}
            />
          ) : activeTab === SettingsSection.Extensions ? (
            <ExtensionsTab bridge={bridge} focusTarget={effectiveFocusTarget} onOpenArmory={onOpenArmory} />
          ) : activeTab === SettingsSection.Checkup ? (
            <CheckupPanel
              bridge={bridge}
              onOpenSetup={onOpenSetup}
              onOpenModelSettings={() => onSectionChange(SettingsSection.Model)}
              onOpenArmory={onOpenArmory}
              onOpenSettings={() => onSectionChange(SettingsSection.General)}
            />
          ) : activeTab === SettingsSection.Model ? (
            <div className="px-sidebar-stack" data-testid="settings-model-tab">
              <div className="px-row-between">
                <span className="px-label">Active Chat Model Route</span>
                <PixelBadge tone={modelStatus?.ready ? BadgeTone.Ready : BadgeTone.NeedsYou}>
                  {modelStatus?.ready ? "Ready" : "Not Ready"}
                </PixelBadge>
              </div>
              {modelStatus ? (
                <div className="px-list-item">
                  <div><strong>{modelStatus.modelLabel}</strong></div>
                  <div className="px-muted">Source: {humanizeProviderPolicy(modelStatus.providerPolicy)}</div>
                  <div className="px-muted">Route: {humanizeModelProfile(modelStatus.configuredProfile)}</div>
                  {modelStatus.reasons.length > 0 ? (
                    <div className="px-muted">
                      Notes: {modelStatus.reasons.map(humanizeReadinessReason).join(" · ")}
                    </div>
                  ) : null}
                </div>
              ) : (
                <div className="px-muted">Loading model status…</div>
              )}
              <ModelConfigSection
                bridge={bridge}
                mobileLocked={mobileLocked}
                onUpdated={() => void loadTab(SettingsSection.Model)}
              />
              <LocalModelPackCard bridge={bridge} mobileLocked={mobileLocked} />
            </div>
          ) : activeTab === SettingsSection.General ? (
            <div className="px-editor-grid">
              <label className="px-form-row">
                <span className="px-label">Interruption Mode</span>
                <select
                  className="px-select"
                  aria-label="Interruption Mode"
                  value={interruptionMode}
                  disabled={busyKey === "/api/settings/interruption-mode"}
                  onChange={(e) =>
                    void updatePolicy(
                      "/api/settings/interruption-mode",
                      e.target.value,
                      "interruption mode",
                      setInterruptionMode,
                    )
                  }
                >
                  <option value="focus">Focus</option>
                  <option value="balanced">Balanced</option>
                  <option value="active">Active</option>
                </select>
              </label>

              <label className="px-form-row">
                <span className="px-label">Tool Policy Mode</span>
                <select
                  className="px-select"
                  aria-label="Tool Policy Mode"
                  value={toolPolicyMode}
                  disabled={busyKey === "/api/settings/tool-policy-mode"}
                  onChange={(e) =>
                    void updatePolicy(
                      "/api/settings/tool-policy-mode",
                      e.target.value,
                      "tool policy mode",
                      setToolPolicyMode,
                    )
                  }
                >
                  <option value="safe">Safe</option>
                  <option value="balanced">Balanced</option>
                  <option value="full">Full</option>
                </select>
              </label>

              <label className="px-form-row">
                <span className="px-label">Approval Mode</span>
                <select
                  className="px-select"
                  aria-label="Approval Mode"
                  value={approvalMode}
                  disabled={busyKey === "/api/settings/approval-mode"}
                  onChange={(e) =>
                    void updatePolicy(
                      "/api/settings/approval-mode",
                      e.target.value,
                      "approval mode",
                      setApprovalMode,
                    )
                  }
                >
                  <option value="high_risk">High Risk</option>
                  <option value="off">Off</option>
                </select>
              </label>

              <label className="px-form-row">
                <span className="px-label">MCP Policy Mode</span>
                <select
                  className="px-select"
                  aria-label="MCP Policy Mode"
                  value={mcpPolicyMode}
                  disabled={busyKey === "/api/settings/mcp-policy-mode"}
                  onChange={(e) =>
                    void updatePolicy(
                      "/api/settings/mcp-policy-mode",
                      e.target.value,
                      "MCP policy mode",
                      setMcpPolicyMode,
                    )
                  }
                >
                  <option value="disabled">Disabled</option>
                  <option value="approval">Approval</option>
                  <option value="full">Full</option>
                </select>
              </label>
            </div>
          ) : activeTab === SettingsSection.Security ? (
            <>
              <AccountRecoverySection
                bridge={bridge}
                mobileLocked={mobileLocked}
                focused={effectiveFocusTarget === "account-recovery"}
                onRevoked={onOwnershipRevoked}
              />
              <div className="px-label">Pending Approvals ({pendingApprovals.length})</div>
              {pendingApprovals.length === 0 ? (
                <div className="px-muted">No pending approvals.</div>
              ) : (
                <ul className="px-list">
                  {pendingApprovals.map((item) => {
                    const card: ActionApprovalCardPayload | null = item.action_approval_card ?? null;
                    if (card) {
                      return (
                        <li key={item.id} className="px-list-item">
                          <ActionApprovalCard
                            card={card}
                            busy={busyKey === `approval:${item.id}`}
                            mobileLocked={false}
                            onApprove={(approvedCard, options) =>
                              void handleApprovalDecision(
                                approvedCard.approval_id,
                                "approve",
                                approvedCard.payload_digest,
                                options,
                              )
                            }
                            onDiscard={(discardedCard) =>
                              void handleApprovalDecision(discardedCard.approval_id, "deny")
                            }
                          />
                        </li>
                      );
                    }
                    const requiresDigest =
                      Boolean(item.payload_digest)
                      || Boolean(item.expected_payload_digest)
                      || item.require_exact_payload_digest === true;
                    const isProtected =
                      item.tool_name === "connector.send"
                      || item.tool_name === "governed_write.execute"
                      || item.tool_name === "browser.forgejo-forms.v1"
                      || requiresDigest;
                    return (
                      <li key={item.id} className="px-list-item">
                        <div className="px-row-between">
                          <strong>{item.tool_name}</strong>
                          <PixelBadge tone={BadgeTone.NeedsYou}>{item.risk_level}</PixelBadge>
                        </div>
                        {item.summary ? <div className="px-muted">{item.summary}</div> : null}
                        {isProtected ? (
                          <div className="px-muted">
                            Exact payload review is required before approving this action.
                          </div>
                        ) : null}
                        <div className="px-row-gap">
                          {!isProtected ? (
                            <PixelButton
                              variant={ButtonVariant.Primary}
                              disabled={busyKey === `approval:${item.id}`}
                              onClick={() => void handleApprovalDecision(item.id, "approve")}
                            >
                              <PixelIcon name={PixelIconName.Check} />
                              <span>Approve</span>
                            </PixelButton>
                          ) : onOpenProtectedReview && item.tool_name === "connector.send" ? (
                            <PixelButton
                              variant={ButtonVariant.Secondary}
                              disabled={busyKey === `approval:${item.id}`}
                              data-testid="open-protected-review-btn"
                              onClick={() => onOpenProtectedReview(item)}
                            >
                              <PixelIcon name={PixelIconName.Shield} />
                              <span>Open protected review</span>
                            </PixelButton>
                          ) : null}
                          <PixelButton
                            variant={ButtonVariant.Danger}
                            disabled={busyKey === `approval:${item.id}`}
                            onClick={() => void handleApprovalDecision(item.id, "deny")}
                          >
                            <PixelIcon name={PixelIconName.Close} />
                            <span>Deny</span>
                          </PixelButton>
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}

              <div className="px-label">Vault Keys ({vaultKeys.length})</div>
              {vaultKeys.length === 0 ? (
                <div className="px-muted">No vault keys stored.</div>
              ) : (
                <ul className="px-list">
                  {vaultKeys.map((entry) => (
                    <li key={entry.key} className="px-list-item">
                      <div className="px-row-between">
                        <strong>{entry.key}</strong>
                        <PixelButton
                          variant={ButtonVariant.Danger}
                          disabled={busyKey === `vault:${entry.key}`}
                          onClick={() => void handleDeleteVaultKey(entry.key)}
                        >
                          <span>Delete</span>
                        </PixelButton>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
              <DedicatedBrowserProfileCard bridge={bridge} mobileLocked={mobileLocked} />
              <DesktopControlLaneCard bridge={bridge} />
            </>
          ) : activeTab === SettingsSection.Audit ? (
            <>
              <div className="px-label">Recent Audit Events ({auditEvents.length})</div>
              {auditEvents.length === 0 ? (
                <div className="px-muted">No audit events recorded.</div>
              ) : (
                <ul className="px-list">
                  {auditEvents.map((ev, idx) => (
                    <li key={String(ev.id ?? `${ev.event_type}-${idx}`)} className="px-list-item">
                      <div className="px-row-between">
                        <strong>{ev.event_type}</strong>
                        {ev.tool_name ? <PixelBadge tone={BadgeTone.Working}>{ev.tool_name}</PixelBadge> : null}
                      </div>
                      {ev.summary ? <div className="px-muted">{ev.summary}</div> : null}
                      {ev.created_at ? <div className="px-muted">{ev.created_at}</div> : null}
                    </li>
                  ))}
                </ul>
              )}
            </>
          ) : activeTab === SettingsSection.Grants ? (
            <>
              <div className="px-row-between">
                <div className="px-label">Effective Grants ({grants.length})</div>
                {grantsTruncated ? <PixelBadge tone={BadgeTone.NeedsYou}>Truncated</PixelBadge> : null}
              </div>
              {grantsUnavailable.length > 0 ? (
                <div className="px-muted">Unavailable sources: {grantsUnavailable.join(", ")}</div>
              ) : null}
              {grants.length === 0 ? (
                <div className="px-muted">No active grants reported.</div>
              ) : (
                <ul className="px-list">
                  {grants.map((grant) => {
                    const canRevoke =
                      Array.isArray(grant.controls)
                      && (grant.controls.includes("revoke") || grant.controls.includes("deny"));
                    return (
                      <li key={grant.grant_id} className="px-list-item">
                        <div className="px-row-between">
                          <strong>{grant.label ?? grant.title ?? grant.grant_id}</strong>
                          <PixelBadge tone={BadgeTone.Working}>{grant.kind ?? grant.status ?? "grant"}</PixelBadge>
                        </div>
                        {grant.scope ? <div className="px-muted">{grant.scope}</div> : null}
                        {canRevoke ? (
                          <div className="px-row-gap">
                            <PixelButton
                              variant={ButtonVariant.Danger}
                              disabled={busyKey === `grant:${grant.grant_id}`}
                              onClick={() => void handleRevokeGrant(grant)}
                            >
                              <span>Revoke</span>
                            </PixelButton>
                          </div>
                        ) : null}
                      </li>
                    );
                  })}
                </ul>
              )}
            </>
          ) : (
            <>
              {mobileLocked === false ? (
                <div className="px-row-between">
                  <span className="px-label">Node Capabilities</span>
                  <PixelButton
                    variant={ButtonVariant.Primary}
                    data-testid="settings-add-capability-btn"
                    onClick={() => setAddCapabilityOpen(true)}
                  >
                    <span>+ Add Capability</span>
                  </PixelButton>
                </div>
              ) : null}
              <DeviceMeshGrid bridge={bridge} mobileLocked={mobileLocked} />
              {mobileLocked === false ? (
                <AddCapabilityWizard
                  bridge={bridge}
                  open={addCapabilityOpen}
                  mobileLocked={mobileLocked}
                  onClose={() => setAddCapabilityOpen(false)}
                  onOpenSettings={(nextSection) => {
                    if (nextSection) {
                      onSectionChange(nextSection);
                      void loadTab(nextSection);
                    }
                  }}
                  onCompleted={() => void loadTab(SettingsSection.Devices)}
                />
              ) : null}
              <DevicePairingCards
                bridge={bridge}
                mobileLocked={mobileLocked}
                onPaired={() => void loadTab(SettingsSection.Devices)}
              />
              <div className="px-label">Paired Devices ({devices.length})</div>
              {devices.length === 0 ? (
                <div className="px-muted">No paired devices found.</div>
              ) : (
                <ul className="px-list">
                  {devices.map((device) => (
                    <li key={`${device.kind}:${device.id}`} className="px-list-item">
                      <div className="px-row-between">
                        <strong>{device.label}</strong>
                        <PixelBadge tone={device.state === "paired" ? BadgeTone.Ready : BadgeTone.Off}>
                          {device.state}
                        </PixelBadge>
                      </div>
                      {device.detail ? <div className="px-muted">{device.detail}</div> : null}
                      {(device.kind === "coach_phone" || device.kind === "desktop_daemon") && device.state === "paired" ? (
                        <div className="px-row-gap">
                          <PixelButton
                            variant={ButtonVariant.Danger}
                            disabled={busyKey === `device:${device.kind}:${device.id}`}
                            onClick={() => void handleRevokeDevice(device)}
                          >
                            <span>Revoke</span>
                          </PixelButton>
                        </div>
                      ) : null}
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
        </div>
      </PixelFrame>
    </div>
  );
}
