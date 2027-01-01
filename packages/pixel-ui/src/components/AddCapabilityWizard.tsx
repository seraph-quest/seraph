import { useCallback, useEffect, useRef, useState } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  MeshNodeKind,
  MeshNodeStatus,
  NodeCapabilityRiskTier,
  NodeCapabilityState,
  PixelIconName,
  SettingsSection,
  type DeviceMeshSnapshot,
  type MeshNodeProbeResponse,
  type MeshNodeSummary,
  type NodeCapabilityItem,
} from "../types";
import { humanizeError } from "../lib/humanErrors";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export enum CapabilityTemplateId {
  GithubCli = "github_cli",
  GmailCalendar = "gmail_calendar",
  Forgejo = "forgejo",
  Telegram = "telegram",
  BrowserCompanion = "browser_companion",
  DesktopControl = "desktop_control",
  CustomMcpServer = "custom_mcp_server",
}

export interface CapabilityTemplateSpec {
  id: CapabilityTemplateId;
  name: string;
  description: string;
  supportedKinds: ReadonlyArray<MeshNodeKind>;
  riskTier: NodeCapabilityRiskTier;
  governanceLabel: string;
  capabilityIdPrefix?: string;
}

export const CAPABILITY_TEMPLATES: ReadonlyArray<CapabilityTemplateSpec> = [
  {
    id: CapabilityTemplateId.GithubCli,
    name: "GitHub CLI",
    description: "Read repository summaries and pull request activity via gh CLI on your host.",
    supportedKinds: [MeshNodeKind.CoreHost],
    riskTier: NodeCapabilityRiskTier.ReadOnly,
    governanceLabel: "Read-Only",
    capabilityIdPrefix: "cli:github",
  },
  {
    id: CapabilityTemplateId.GmailCalendar,
    name: "Gmail / Calendar",
    description: "Connect Gmail and Google Calendar via OAuth on Seraph Core with explicit consent.",
    supportedKinds: [MeshNodeKind.CoreHost],
    riskTier: NodeCapabilityRiskTier.ApprovalRequired,
    governanceLabel: "Approval Required (Writes)",
    capabilityIdPrefix: "connector:",
  },
  {
    id: CapabilityTemplateId.Forgejo,
    name: "Forgejo",
    description: "Connect your Forgejo instance on Seraph Core for repo reads and governed actions.",
    supportedKinds: [MeshNodeKind.CoreHost],
    riskTier: NodeCapabilityRiskTier.ApprovalRequired,
    governanceLabel: "Approval Required (Writes)",
    capabilityIdPrefix: "connector:",
  },
  {
    id: CapabilityTemplateId.Telegram,
    name: "Telegram",
    description: "Pair Telegram on Seraph Core with outbound send queue approvals.",
    supportedKinds: [MeshNodeKind.CoreHost],
    riskTier: NodeCapabilityRiskTier.ApprovalRequired,
    governanceLabel: "Always Requires Approval",
    capabilityIdPrefix: "connector:",
  },
  {
    id: CapabilityTemplateId.BrowserCompanion,
    name: "Browser Companion",
    description: "Uses a separate Seraph-only browser profile with approved websites and your approval before making changes.",
    supportedKinds: [MeshNodeKind.CoreHost, MeshNodeKind.DesktopDaemon],
    riskTier: NodeCapabilityRiskTier.ApprovalRequired,
    governanceLabel: "Separate Profile + Approval Before Changes",
    capabilityIdPrefix: "browser:",
  },
  {
    id: CapabilityTemplateId.DesktopControl,
    name: "Desktop Control",
    description: "Opt-in OS accessibility tree reads and bounded UI actions on a paired Desktop Daemon.",
    supportedKinds: [MeshNodeKind.DesktopDaemon],
    riskTier: NodeCapabilityRiskTier.HighRisk,
    governanceLabel: "High Risk (Host Opt-In + Approval Before Changes)",
    capabilityIdPrefix: "desktop:control",
  },
  {
    id: CapabilityTemplateId.CustomMcpServer,
    name: "Custom MCP Server",
    description: "Register a Core or Edge MCP server in seraph.plugins.yaml pinned to a specific node.",
    supportedKinds: [MeshNodeKind.CoreHost, MeshNodeKind.DesktopDaemon],
    riskTier: NodeCapabilityRiskTier.ApprovalRequired,
    governanceLabel: "Approval Required",
    capabilityIdPrefix: "mcp:",
  },
];

const STEP_LABELS = [
  "1. Choose Machine",
  "2. Choose Capability",
  "3. Guided Setup",
  "4. Live Status Readback",
] as const;

export interface AddCapabilityWizardProps {
  bridge: SeraphHostBridge;
  open: boolean;
  mobileLocked?: boolean | null;
  onClose: () => void;
  onOpenSettings?: (section?: SettingsSection, focusTarget?: string) => void;
  onCompleted?: () => void;
}

function nodeStatusTone(status: MeshNodeStatus): BadgeTone {
  switch (status) {
    case MeshNodeStatus.Online:
      return BadgeTone.Ready;
    case MeshNodeStatus.Stale:
      return BadgeTone.NeedsYou;
    case MeshNodeStatus.Revoked:
      return BadgeTone.Blocked;
    default:
      return BadgeTone.Off;
  }
}

function nodeKindLabel(kind: MeshNodeKind): string {
  switch (kind) {
    case MeshNodeKind.CoreHost:
      return "Core Host";
    case MeshNodeKind.DesktopDaemon:
      return "Desktop Daemon";
    case MeshNodeKind.CoachPhone:
      return "Coach Phone";
    default:
      return "Node Adapter";
  }
}

function capabilityStateTone(state: NodeCapabilityState): BadgeTone {
  switch (state) {
    case NodeCapabilityState.Ready:
      return BadgeTone.Ready;
    case NodeCapabilityState.NeedsAuth:
    case NodeCapabilityState.NeedsSetup:
      return BadgeTone.NeedsYou;
    case NodeCapabilityState.Blocked:
      return BadgeTone.Blocked;
    default:
      return BadgeTone.Off;
  }
}

function riskTierTone(tier: NodeCapabilityRiskTier): BadgeTone {
  switch (tier) {
    case NodeCapabilityRiskTier.ReadOnly:
    case NodeCapabilityRiskTier.LowRiskLocal:
      return BadgeTone.Ready;
    case NodeCapabilityRiskTier.ApprovalRequired:
      return BadgeTone.NeedsYou;
    case NodeCapabilityRiskTier.HighRisk:
      return BadgeTone.Blocked;
    default:
      return BadgeTone.Off;
  }
}

async function readErrorText(resp: Response, fallback: string): Promise<string> {
  try {
    const payload = (await resp.json()) as { detail?: unknown };
    if (typeof payload.detail === "string" && payload.detail.trim()) {
      return humanizeError(payload.detail, resp.status).summary;
    }
    if (payload.detail && typeof payload.detail === "object") {
      const code = (payload.detail as { code?: unknown }).code;
      if (typeof code === "string" && code.trim()) {
        return humanizeError(code, resp.status).summary;
      }
    }
  } catch {
    // Non-JSON error body; fall through.
  }
  return `${fallback} (HTTP ${resp.status}).`;
}

const SAFE_SSH_HOST_RE = /^[A-Za-z0-9._-]+$/;

function safeSshHostTarget(label?: string | null): string {
  const trimmed = (label ?? "").trim();
  if (trimmed && SAFE_SSH_HOST_RE.test(trimmed)) {
    return trimmed;
  }
  return "<your-seraph-host>";
}

export function AddCapabilityWizard({
  bridge,
  open,
  mobileLocked = false,
  onClose,
  onOpenSettings,
  onCompleted,
}: AddCapabilityWizardProps) {
  const [step, setStep] = useState(0);
  const [snapshot, setSnapshot] = useState<DeviceMeshSnapshot | null>(null);
  const [loadingMesh, setLoadingMesh] = useState(false);
  const [meshError, setMeshError] = useState<string | null>(null);

  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [selectedTemplateId, setSelectedTemplateId] = useState<CapabilityTemplateId | null>(null);

  const [probing, setProbing] = useState(false);
  const [probeResult, setProbeResult] = useState<MeshNodeProbeResponse | null>(null);
  const [probeError, setProbeError] = useState<string | null>(null);
  const [copiedCommand, setCopiedCommand] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);
  const probeSeqRef = useRef(0);
  const meshAbortRef = useRef<AbortController | null>(null);
  const probeAbortRef = useRef<AbortController | null>(null);

  const abortMesh = useCallback(() => {
    meshAbortRef.current?.abort();
    meshAbortRef.current = null;
  }, []);

  const abortProbe = useCallback(() => {
    probeAbortRef.current?.abort();
    probeAbortRef.current = null;
    probeSeqRef.current += 1;
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
      abortMesh();
      abortProbe();
    };
  }, [abortMesh, abortProbe]);

  const loadMesh = useCallback(async () => {
    if (mobileLocked !== false) return;
    abortMesh();
    const controller = new AbortController();
    meshAbortRef.current = controller;
    const seq = ++loadSeqRef.current;
    const isCurrent = () =>
      mountedRef.current && loadSeqRef.current === seq && !controller.signal.aborted;
    setLoadingMesh(true);
    setMeshError(null);
    try {
      const resp = await bridge.apiFetch("/api/nodes/mesh", {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!isCurrent()) return;
      if (!resp.ok) {
        setMeshError(await readErrorText(resp, "Could not load device mesh"));
        return;
      }
      const data = (await resp.json()) as DeviceMeshSnapshot;
      if (!isCurrent()) return;
      setSnapshot(data);
      setSelectedNodeId((prev) => {
        if (prev && data.nodes.some((n) => n.node_id === prev)) return prev;
        return data.nodes[0]?.node_id ?? null;
      });
    } catch {
      if (isCurrent()) setMeshError("Could not load device mesh due to a network error.");
    } finally {
      if (isCurrent()) setLoadingMesh(false);
    }
  }, [bridge, mobileLocked, abortMesh]);

  useEffect(() => {
    if (!open || mobileLocked !== false) {
      abortMesh();
      abortProbe();
      return;
    }
    setStep(0);
    setSelectedTemplateId(null);
    setProbeResult(null);
    setProbeError(null);
    setProbing(false);
    setCopiedCommand(null);
    void loadMesh();
  }, [open, mobileLocked, loadMesh, abortMesh, abortProbe]);

  useEffect(() => {
    abortProbe();
    setProbeResult(null);
    setProbeError(null);
    setProbing(false);
  }, [selectedNodeId, abortProbe]);

  if (!open || mobileLocked !== false) {
    return null;
  }

  const nodes = snapshot?.nodes ?? [];
  const selectedNode: MeshNodeSummary | null =
    nodes.find((n) => n.node_id === selectedNodeId) ?? null;
  const selectedTemplate: CapabilityTemplateSpec | null =
    CAPABILITY_TEMPLATES.find((t) => t.id === selectedTemplateId) ?? null;

  const handleCopyCommand = async (cmd: string) => {
    if (!navigator.clipboard?.writeText) {
      return;
    }
    try {
      await navigator.clipboard.writeText(cmd);
      if (mountedRef.current) {
        setCopiedCommand(cmd);
      }
    } catch {
      // Clipboard write failed; do not falsely report Copied.
    }
  };

  const handleProbeNode = async () => {
    if (!selectedNode || mobileLocked !== false) return;
    abortProbe();
    const controller = new AbortController();
    probeAbortRef.current = controller;
    const seq = ++probeSeqRef.current;
    const isCurrent = () =>
      mountedRef.current && probeSeqRef.current === seq && !controller.signal.aborted;
    setProbing(true);
    setProbeError(null);
    setProbeResult(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/nodes/mesh/${encodeURIComponent(selectedNode.node_id)}/probe`,
        {
          method: "POST",
          cache: "no-store",
          signal: controller.signal,
        },
      );
      if (!isCurrent()) return;
      if (!resp.ok) {
        setProbeError(await readErrorText(resp, `Probe failed for '${selectedNode.label}'`));
        return;
      }
      const data = (await resp.json()) as MeshNodeProbeResponse;
      if (!isCurrent()) return;
      setProbeResult(data);
    } catch {
      if (isCurrent()) {
        setProbeError(`Probe failed for '${selectedNode.label}' due to a network error.`);
      }
    } finally {
      if (isCurrent()) setProbing(false);
    }
  };

  const handleOpenConnectors = () => {
    if (onOpenSettings) {
      onOpenSettings(SettingsSection.Integrations);
      onClose();
      return;
    }
    if (typeof window !== "undefined" && typeof window.open === "function") {
      window.open("/#settings-integrations", "_blank", "noopener,noreferrer");
    }
  };

  const handleAdvanceToReadback = async () => {
    setStep(3);
    await loadMesh();
  };

  const canGoNext =
    (step === 0 && selectedNode !== null) ||
    (step === 1 &&
      selectedTemplate !== null &&
      selectedNode !== null &&
      selectedTemplate.supportedKinds.includes(selectedNode.kind)) ||
    step === 2;

  const hostTarget = selectedNode?.label || selectedNode?.node_id || "core-host";
  const sshGhCommand = `ssh ${safeSshHostTarget(selectedNode?.label)} gh auth login`;
  const yamlSnippet =
    selectedNode?.kind === MeshNodeKind.DesktopDaemon
      ? `mcp_servers:\n  my-edge-tool:\n    enabled: true\n    location: edge\n    target_node_id: ${selectedNode.node_id}\n    transport: stdio\n    command: uvx`
      : `mcp_servers:\n  my-core-tool:\n    enabled: true\n    location: core\n    transport: streamable-http\n    url: https://example.com/mcp`;

  const liveCapabilities: NodeCapabilityItem[] = selectedNode?.typed_capabilities ?? [];

  return (
    <div
      className="px-modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="Add Capability Wizard"
      data-testid="add-capability-wizard"
    >
      <PixelFrame variant={FrameVariant.Gold} className="px-modal" style={{ maxWidth: "680px", width: "92vw" }}>
        <div className="px-row-between">
          <div>
            <h2 className="px-title" style={{ margin: 0 }}>Add Capability</h2>
            <div className="px-muted">{STEP_LABELS[step]}</div>
          </div>
          <PixelButton
            variant={ButtonVariant.Ghost}
            aria-label="Close Add Capability Wizard"
            onClick={onClose}
          >
            <PixelIcon name={PixelIconName.Close} />
            <span>Close</span>
          </PixelButton>
        </div>

        <div className="px-row-gap" style={{ flexWrap: "wrap", marginTop: "0.5rem" }}>
          {STEP_LABELS.map((label, idx) => (
            <PixelBadge
              key={label}
              tone={idx === step ? BadgeTone.Working : idx < step ? BadgeTone.Ready : BadgeTone.Off}
            >
              {label}
            </PixelBadge>
          ))}
        </div>

        {meshError ? (
          <div className="px-muted" role="alert" style={{ color: "var(--px-danger)" }}>
            {meshError}
          </div>
        ) : null}

        {/* Step 1: Choose Machine */}
        {step === 0 ? (
          <div className="px-sidebar-stack" data-testid="wizard-step-machine" style={{ marginTop: "0.75rem" }}>
            <div className="px-muted">
              Select which machine in your Seraph mesh will host this capability.
            </div>
            {loadingMesh && nodes.length === 0 ? (
              <div className="px-muted">Loading live machines…</div>
            ) : nodes.length === 0 ? (
              <div className="px-muted">No machines found in your device mesh.</div>
            ) : (
              <div className="px-sidebar-stack" style={{ gap: "0.5rem" }}>
                {nodes.map((node) => {
                  const selected = node.node_id === selectedNodeId;
                  return (
                    <button
                      key={node.node_id}
                      type="button"
                      data-testid={`wizard-node-${node.node_id}`}
                      aria-pressed={selected}
                      onClick={() => {
                        setSelectedNodeId(node.node_id);
                        setSelectedTemplateId(null);
                      }}
                      className="px-editor-card"
                      style={{
                        textAlign: "left",
                        cursor: "pointer",
                        border: selected
                          ? "2px solid var(--px-accent, #c9a227)"
                          : "1px solid var(--px-border, #333)",
                        padding: "0.65rem 0.8rem",
                        background: selected ? "rgba(201, 162, 39, 0.12)" : "transparent",
                      }}
                    >
                      <div className="px-row-between">
                        <strong>{node.label}</strong>
                        <PixelBadge tone={nodeStatusTone(node.status)}>{node.status}</PixelBadge>
                      </div>
                      <div className="px-row-gap" style={{ flexWrap: "wrap", marginTop: "0.25rem" }}>
                        <PixelBadge tone={BadgeTone.Off}>{nodeKindLabel(node.kind)}</PixelBadge>
                        <PixelBadge tone={BadgeTone.Off}>{node.platform}</PixelBadge>
                        <span className="px-muted">id: {node.node_id}</span>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        ) : null}

        {/* Step 2: Choose Capability */}
        {step === 1 && selectedNode ? (
          <div className="px-sidebar-stack" data-testid="wizard-step-capability" style={{ marginTop: "0.75rem" }}>
            <div className="px-muted">
              Choose a capability template for <strong>{selectedNode.label}</strong> ({nodeKindLabel(selectedNode.kind)}).
            </div>
            <div className="px-sidebar-stack" style={{ gap: "0.5rem", maxHeight: "340px", overflowY: "auto" }}>
              {CAPABILITY_TEMPLATES.map((tpl) => {
                const supported = tpl.supportedKinds.includes(selectedNode.kind);
                const selected = tpl.id === selectedTemplateId;
                return (
                  <button
                    key={tpl.id}
                    type="button"
                    disabled={!supported}
                    data-testid={`wizard-template-${tpl.id}`}
                    aria-pressed={selected}
                    onClick={() => setSelectedTemplateId(tpl.id)}
                    className="px-editor-card"
                    style={{
                      textAlign: "left",
                      cursor: supported ? "pointer" : "not-allowed",
                      opacity: supported ? 1 : 0.45,
                      border: selected
                        ? "2px solid var(--px-accent, #c9a227)"
                        : "1px solid var(--px-border, #333)",
                      padding: "0.65rem 0.8rem",
                      background: selected ? "rgba(201, 162, 39, 0.12)" : "transparent",
                    }}
                  >
                    <div className="px-row-between">
                      <strong>{tpl.name}</strong>
                      <PixelBadge tone={riskTierTone(tpl.riskTier)}>{tpl.governanceLabel}</PixelBadge>
                    </div>
                    <div className="px-muted" style={{ marginTop: "0.25rem" }}>
                      {tpl.description}
                    </div>
                    <div className="px-row-gap" style={{ flexWrap: "wrap", marginTop: "0.3rem" }}>
                      {tpl.supportedKinds.map((k) => (
                        <PixelBadge key={k} tone={BadgeTone.Off}>
                          {nodeKindLabel(k)}
                        </PixelBadge>
                      ))}
                      {!supported ? (
                        <span className="px-muted">Not supported on {nodeKindLabel(selectedNode.kind)}</span>
                      ) : null}
                    </div>
                  </button>
                );
              })}
            </div>
          </div>
        ) : null}

        {/* Step 3: Guided Setup */}
        {step === 2 && selectedNode && selectedTemplate ? (
          <div className="px-sidebar-stack" data-testid="wizard-step-setup" style={{ marginTop: "0.75rem" }}>
            <div className="px-row-between">
              <strong>
                {selectedTemplate.name} on {selectedNode.label}
              </strong>
              <PixelBadge tone={riskTierTone(selectedTemplate.riskTier)}>
                {selectedTemplate.governanceLabel}
              </PixelBadge>
            </div>

            {selectedTemplate.id === CapabilityTemplateId.GithubCli ? (
              <PixelFrame className="px-editor-card">
                <div className="px-label">Authenticate GitHub CLI on {hostTarget}</div>
                <div className="px-muted">
                  Run this command to authenticate <code>gh</code> directly on your Core host (
                  <strong>{hostTarget}</strong>):
                </div>
                <div className="px-row-between" style={{ marginTop: "0.4rem", gap: "0.5rem" }}>
                  <code data-testid="wizard-ssh-command">{sshGhCommand}</code>
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    onClick={() => void handleCopyCommand(sshGhCommand)}
                  >
                    <span>{copiedCommand === sshGhCommand ? "Copied" : "Copy"}</span>
                  </PixelButton>
                </div>
              </PixelFrame>
            ) : null}

            {(selectedTemplate.id === CapabilityTemplateId.GmailCalendar ||
              selectedTemplate.id === CapabilityTemplateId.Forgejo ||
              selectedTemplate.id === CapabilityTemplateId.Telegram) ? (
              <PixelFrame className="px-editor-card">
                <div className="px-label">OAuth &amp; Connector Setup on {hostTarget}</div>
                <div className="px-muted">
                  Complete {selectedTemplate.name} authorization in Seraph Core&apos;s Connectors panel on{" "}
                  <strong>{hostTarget}</strong>. Credentials stay sealed in Seraph&apos;s vault.
                </div>
                <div className="px-row-gap" style={{ marginTop: "0.5rem" }}>
                  <PixelButton
                    variant={ButtonVariant.Primary}
                    data-testid="wizard-open-connectors"
                    onClick={handleOpenConnectors}
                  >
                    <span>Open in Browser / Connectors</span>
                  </PixelButton>
                </div>
              </PixelFrame>
            ) : null}

            {selectedTemplate.id === CapabilityTemplateId.BrowserCompanion ? (
              <PixelFrame className="px-editor-card" data-testid="wizard-browser-disclosure">
                <div className="px-label">Dedicated Browser Profile &amp; Safety Rules</div>
                <ul className="px-list" style={{ margin: "0.4rem 0" }}>
                  <li className="px-muted">
                    <strong>Dedicated Profile Only:</strong> Seraph uses an isolated browser profile — never
                    your personal default browser profile.
                  </li>
                  <li className="px-muted">
                    <strong>Approved Websites Only:</strong> Every webpage visit is checked against Seraph&apos;s
                    allowed site list before opening.
                  </li>
                  <li className="px-muted">
                    <strong>Asks Before Changes:</strong> Clicks, form fills, and submissions always wait for
                    your approval of the exact action first.
                  </li>
                </ul>
                <details className="px-muted" style={{ marginTop: "0.4rem" }}>
                  <summary style={{ cursor: "pointer" }}>Advanced details</summary>
                  <div>
                    Engine: <code>dsh-browser-agent</code> · Policy: <code>site_policy</code> · Approvals require
                    exact SHA-256 digest confirmation.
                  </div>
                </details>
              </PixelFrame>
            ) : null}

            {selectedTemplate.id === CapabilityTemplateId.DesktopControl ? (
              <PixelFrame className="px-editor-card">
                <div className="px-label">Desktop Control Opt-In on {selectedNode.label}</div>
                <div className="px-muted">
                  Start <code>seraph-daemon run --desktop-control-opt-in</code> on{" "}
                  <strong>{selectedNode.label}</strong> (<code>{selectedNode.node_id}</code>) and enable the
                  host-side Desktop Control toggle + per-app grants in Seraph Core. Every OS action waits for
                  your approval first.
                </div>
                <details className="px-muted" style={{ marginTop: "0.4rem" }}>
                  <summary style={{ cursor: "pointer" }}>Advanced details</summary>
                  <div>Every OS action requires exact-digest operator approval.</div>
                </details>
              </PixelFrame>
            ) : null}

            {selectedTemplate.id === CapabilityTemplateId.CustomMcpServer ? (
              <PixelFrame className="px-editor-card">
                <div className="px-label">
                  Configure seraph.plugins.yaml for {selectedNode.label} ({selectedNode.node_id})
                </div>
                <pre
                  style={{
                    margin: "0.4rem 0",
                    padding: "0.5rem",
                    overflowX: "auto",
                    fontSize: "0.8rem",
                  }}
                >
                  <code>{yamlSnippet}</code>
                </pre>
              </PixelFrame>
            ) : null}

            {selectedNode.kind === MeshNodeKind.DesktopDaemon ? (
              <PixelFrame className="px-editor-card">
                <div className="px-row-between">
                  <div>
                    <div className="px-label">Explicit Edge Node Probe</div>
                    <div className="px-muted">
                      On-demand check via outbound relay (zero startup probing, zero inbound ports).
                    </div>
                  </div>
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    disabled={probing}
                    data-testid="wizard-probe-node"
                    onClick={() => void handleProbeNode()}
                  >
                    <span>{probing ? "Probing…" : "Probe Node Now"}</span>
                  </PixelButton>
                </div>
                {probeError ? (
                  <div className="px-muted" role="alert" style={{ color: "var(--px-danger)", marginTop: "0.4rem" }}>
                    {probeError}
                  </div>
                ) : null}
                {probeResult ? (
                  <div className="px-sidebar-stack" data-testid="wizard-probe-result" style={{ marginTop: "0.5rem" }}>
                    <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                      <PixelBadge tone={probeResult.bridge_reachable ? BadgeTone.Ready : BadgeTone.NeedsYou}>
                        Bridge: {probeResult.bridge_reachable ? "Reachable" : "Not Reachable"}
                      </PixelBadge>
                      <PixelBadge tone={BadgeTone.Off}>
                        Edge MCPs: {probeResult.edge_mcp_servers.length}
                      </PixelBadge>
                    </div>
                    {probeResult.edge_mcp_servers.length > 0 ? (
                      <div className="px-muted">
                        Detected edge servers: {probeResult.edge_mcp_servers.join(", ")}
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </PixelFrame>
            ) : null}
          </div>
        ) : null}

        {/* Step 4: Live Status Readback */}
        {step === 3 && selectedNode ? (
          <div className="px-sidebar-stack" data-testid="wizard-step-readback" style={{ marginTop: "0.75rem" }}>
            <div className="px-row-between">
              <div>
                <strong>Live Capabilities on {selectedNode.label}</strong>
                <div className="px-muted">Refreshed directly from GET /api/nodes/mesh.</div>
              </div>
              <PixelButton
                variant={ButtonVariant.Ghost}
                disabled={loadingMesh}
                data-testid="wizard-refresh-readback"
                onClick={() => void loadMesh()}
              >
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Refresh</span>
              </PixelButton>
            </div>

            {liveCapabilities.length === 0 ? (
              <div className="px-muted">No typed capabilities reported for {selectedNode.label} yet.</div>
            ) : (
              <div className="px-sidebar-stack" style={{ gap: "0.45rem", maxHeight: "300px", overflowY: "auto" }}>
                {liveCapabilities.map((cap) => (
                  <PixelFrame
                    key={cap.id}
                    className="px-editor-card"
                    data-testid={`wizard-readback-cap-${cap.id}`}
                  >
                    <div className="px-row-between">
                      <strong>{cap.display_name}</strong>
                      <PixelBadge tone={capabilityStateTone(cap.state)}>{cap.state}</PixelBadge>
                    </div>
                    {cap.auth_hint ? (
                      <div className="px-muted" style={{ marginTop: "0.2rem" }}>
                        {cap.auth_hint}
                      </div>
                    ) : null}
                  </PixelFrame>
                ))}
              </div>
            )}
          </div>
        ) : null}

        {/* Footer Navigation */}
        <div className="px-row-between" style={{ marginTop: "1rem" }}>
          <div>
            {step > 0 ? (
              <PixelButton
                variant={ButtonVariant.Secondary}
                onClick={() => setStep((s) => Math.max(0, s - 1))}
              >
                <span>Back</span>
              </PixelButton>
            ) : null}
          </div>
          <div className="px-row-gap">
            {step < 2 ? (
              <PixelButton
                variant={ButtonVariant.Primary}
                disabled={!canGoNext}
                data-testid="wizard-next"
                onClick={() => setStep((s) => s + 1)}
              >
                <span>Next</span>
              </PixelButton>
            ) : step === 2 ? (
              <PixelButton
                variant={ButtonVariant.Primary}
                data-testid="wizard-next"
                onClick={() => void handleAdvanceToReadback()}
              >
                <span>Check Live Status</span>
              </PixelButton>
            ) : (
              <PixelButton
                variant={ButtonVariant.Primary}
                data-testid="wizard-done"
                onClick={() => {
                  onCompleted?.();
                  onClose();
                }}
              >
                <span>Done</span>
              </PixelButton>
            )}
          </div>
        </div>
      </PixelFrame>
    </div>
  );
}
