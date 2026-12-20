import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import { BadgeTone, ButtonVariant, FrameVariant } from "../types";
import { PixelBadge, PixelButton, PixelFrame } from "./primitives";

export interface TeamRoleItem {
  role_id: string;
  preset_id: string;
  domain: string;
  description: string;
  allowed_tools: string[];
  max_steps: number;
}

export interface TeamHandoffItem {
  from_role: string;
  to_role: string;
  reason: string;
}

export interface TeamLineageItem {
  run_identity: string;
  parent_job_id?: string | null;
  specialist?: string;
  preset_id?: string;
  workflow_name: string;
  tool_name: string;
  status: string;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface TeamRoleArtifactItem {
  role_id: string;
  preset_id: string;
  status: string;
  output?: string;
  steps_used?: number;
  tool_calls?: string[];
  error?: string | null;
}

export interface TeamHandoffTraceItem {
  handoff_index: number;
  from_role: string;
  to_role: string;
  reason: string;
  artifact_digest?: string;
}

export interface TeamRunRecord {
  run_id: string;
  team_id: string;
  status: string;
  prompt: string;
  role_ids: string[];
  role_artifacts: TeamRoleArtifactItem[];
  handoff_trace: TeamHandoffTraceItem[];
  total_steps: number;
  total_handoffs: number;
  max_steps_budget?: number;
  max_handoffs_budget?: number;
  error?: string | null;
}

export interface SpecialistTeamRoster {
  delegation_enabled: boolean;
  max_children: number;
  manifest: {
    team_id: string;
    max_children: number;
    roles: TeamRoleItem[];
    handoffs: TeamHandoffItem[];
  };
  validation: {
    valid: boolean;
    issues: string[];
  };
  mcp_specialists: Array<{ name: string; description: string }>;
  lineage: TeamLineageItem[];
}

const READ_ONLY_TOOLS = new Set([
  "view_soul",
  "get_goals",
  "get_goal_progress",
  "web_search",
  "browse_webpage",
  "read_file",
  "list_secrets",
  "get_secret_ref",
]);

function isReadonlyRoleItem(role: TeamRoleItem): boolean {
  return role.allowed_tools.every((tool) => READ_ONLY_TOOLS.has(tool));
}

function selectRunnableRoles(roster: SpecialistTeamRoster): TeamRoleItem[] {
  const limit = Math.max(1, Math.min(roster.max_children, roster.manifest.max_children || roster.max_children));
  if (roster.manifest.roles.length <= limit) {
    return roster.manifest.roles;
  }
  return roster.manifest.roles.filter((r) => r.role_id !== "vault_keeper").slice(0, limit);
}

function isValidRole(value: unknown): value is TeamRoleItem {
  if (!value || typeof value !== "object") return false;
  const r = value as Partial<TeamRoleItem>;
  return (
    typeof r.role_id === "string"
    && typeof r.preset_id === "string"
    && typeof r.domain === "string"
    && typeof r.description === "string"
    && Array.isArray(r.allowed_tools)
    && r.allowed_tools.every((t) => typeof t === "string")
    && typeof r.max_steps === "number"
  );
}

function isValidRoster(raw: unknown): raw is SpecialistTeamRoster {
  if (!raw || typeof raw !== "object") return false;
  const c = raw as Partial<SpecialistTeamRoster>;
  return Boolean(
    typeof c.delegation_enabled === "boolean"
    && typeof c.max_children === "number"
    && c.manifest
    && typeof c.manifest.team_id === "string"
    && c.manifest.team_id.length > 0
    && Array.isArray(c.manifest.roles)
    && c.manifest.roles.every(isValidRole)
    && c.validation
    && typeof c.validation.valid === "boolean"
    && (c.manifest.handoffs === undefined || Array.isArray(c.manifest.handoffs))
    && (c.lineage === undefined || Array.isArray(c.lineage))
    && (c.mcp_specialists === undefined || Array.isArray(c.mcp_specialists)),
  );
}

function isValidRoleArtifact(value: unknown): value is TeamRoleArtifactItem {
  if (!value || typeof value !== "object") return false;
  const a = value as Partial<TeamRoleArtifactItem>;
  return (
    typeof a.role_id === "string"
    && typeof a.preset_id === "string"
    && typeof a.status === "string"
    && (a.output === undefined || typeof a.output === "string")
    && (a.steps_used === undefined || typeof a.steps_used === "number")
    && (a.tool_calls === undefined || (Array.isArray(a.tool_calls) && a.tool_calls.every((t) => typeof t === "string")))
    && (a.error === undefined || a.error === null || typeof a.error === "string")
  );
}

function isValidHandoffTrace(value: unknown): value is TeamHandoffTraceItem {
  if (!value || typeof value !== "object") return false;
  const h = value as Partial<TeamHandoffTraceItem>;
  return (
    typeof h.handoff_index === "number"
    && typeof h.from_role === "string"
    && typeof h.to_role === "string"
    && typeof h.reason === "string"
    && (h.artifact_digest === undefined || typeof h.artifact_digest === "string")
  );
}

function lineageBadgeTone(status: string): BadgeTone {
  if (status === "succeeded" || status === "completed") return BadgeTone.Ready;
  if (status === "failed" || status === "cancelled" || status === "degraded" || status === "budget_exhausted") {
    return BadgeTone.Blocked;
  }
  return BadgeTone.Off;
}

function isValidTeamRun(raw: unknown): raw is TeamRunRecord {
  if (!raw || typeof raw !== "object") return false;
  const r = raw as Partial<TeamRunRecord>;
  return Boolean(
    typeof r.run_id === "string"
    && typeof r.team_id === "string"
    && typeof r.status === "string"
    && typeof r.prompt === "string"
    && Array.isArray(r.role_ids)
    && r.role_ids.every((id) => typeof id === "string")
    && Array.isArray(r.role_artifacts)
    && r.role_artifacts.every(isValidRoleArtifact)
    && Array.isArray(r.handoff_trace)
    && r.handoff_trace.every(isValidHandoffTrace)
    && typeof r.total_steps === "number"
    && typeof r.total_handoffs === "number",
  );
}

function isActiveRunStatus(status: string): boolean {
  return status === "running" || status === "pending";
}

export interface SpecialistTeamPanelProps {
  bridge: SeraphHostBridge;
}

export function SpecialistTeamPanel({ bridge }: SpecialistTeamPanelProps) {
  const [roster, setRoster] = useState<SpecialistTeamRoster | null>(null);
  const [mobileLocked, setMobileLocked] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [runPrompt, setRunPrompt] = useState("Coordinate specialist team review");
  const [approveMutating, setApproveMutating] = useState(false);
  const [activeRun, setActiveRun] = useState<TeamRunRecord | null>(null);
  const [runBusy, setRunBusy] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);
  const mountedRef = useRef(true);
  const controllerRef = useRef<AbortController | null>(null);
  const runControllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      controllerRef.current?.abort();
      runControllerRef.current?.abort();
    };
  }, []);

  const runnableRoles = useMemo(
    () => (roster ? selectRunnableRoles(roster) : []),
    [roster],
  );
  const mutatingRunnableRoleIds = useMemo(
    () => runnableRoles.filter((role) => !isReadonlyRoleItem(role)).map((role) => role.role_id),
    [runnableRoles],
  );

  const loadRoster = useCallback(async () => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setLoading(true);
    setError(null);
    try {
      const paired = await isMobilePairingActive(bridge);
      if (!mountedRef.current || controller.signal.aborted) return;
      setMobileLocked(paired);
      if (paired) {
        runControllerRef.current?.abort();
        setRoster(null);
        setActiveRun(null);
        setRunError(null);
        setApproveMutating(false);
        return;
      }
      const resp = await bridge.apiFetch("/api/agent/teams/roster", {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!resp.ok) {
        runControllerRef.current?.abort();
        setRoster(null);
        setActiveRun(null);
        setRunError(null);
        setApproveMutating(false);
        setError(
          resp.status === 401 || resp.status === 403
            ? "Operator sign-in required to view specialist teams."
            : `Could not load specialist teams (HTTP ${resp.status}).`,
        );
        return;
      }
      const data: unknown = await resp.json();
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!isValidRoster(data)) {
        runControllerRef.current?.abort();
        setRoster(null);
        setActiveRun(null);
        setRunError(null);
        setApproveMutating(false);
        setError("Specialist team metadata is currently unavailable.");
        return;
      }
      setRoster(data);
    } catch {
      if (mountedRef.current && !controller.signal.aborted) {
        runControllerRef.current?.abort();
        setRoster(null);
        setActiveRun(null);
        setRunError(null);
        setApproveMutating(false);
        setError("Could not load specialist teams due to a network error.");
      }
    } finally {
      if (mountedRef.current && !controller.signal.aborted) {
        setLoading(false);
      }
    }
  }, [bridge]);

  useEffect(() => {
    void loadRoster();
  }, [loadRoster]);

  const startTeamRun = useCallback(async () => {
    if (!roster) return;
    const trimmed = runPrompt.trim();
    if (!trimmed) {
      setRunError("Enter a bounded objective before starting a specialist team run.");
      return;
    }
    if (mutatingRunnableRoleIds.length > 0 && !approveMutating) {
      setRunError(
        `Approve mutating specialist role(s) (${mutatingRunnableRoleIds.join(", ")}) before running.`,
      );
      return;
    }
    runControllerRef.current?.abort();
    const controller = new AbortController();
    runControllerRef.current = controller;
    setRunBusy(true);
    setRunError(null);
    try {
      const payload: Record<string, unknown> = { prompt: trimmed };
      if (mutatingRunnableRoleIds.length > 0 && approveMutating) {
        payload.approved_mutating_roles = mutatingRunnableRoleIds;
      }
      const resp = await bridge.apiFetch(
        `/api/teams/${encodeURIComponent(roster.manifest.team_id)}/runs`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
          signal: controller.signal,
        },
      );
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!resp.ok) {
        setRunError(
          resp.status === 401 || resp.status === 403
            ? "Operator sign-in or mutating role approval required to run specialist teams."
            : `Could not start specialist team run (HTTP ${resp.status}).`,
        );
        return;
      }
      const data: unknown = await resp.json();
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!isValidTeamRun(data)) {
        setRunError("Specialist team run response was malformed.");
        return;
      }
      setActiveRun(data);
    } catch {
      if (mountedRef.current && !controller.signal.aborted) {
        setRunError("Could not start specialist team run due to a network error.");
      }
    } finally {
      if (mountedRef.current && !controller.signal.aborted) {
        setRunBusy(false);
      }
    }
  }, [bridge, roster, runPrompt, mutatingRunnableRoleIds, approveMutating]);

  const refreshActiveRun = useCallback(async () => {
    if (!activeRun) return;
    runControllerRef.current?.abort();
    const controller = new AbortController();
    runControllerRef.current = controller;
    setRunBusy(true);
    setRunError(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/teams/runs/${encodeURIComponent(activeRun.run_id)}`,
        { cache: "no-store", signal: controller.signal },
      );
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!resp.ok) {
        setRunError(`Could not inspect team run status (HTTP ${resp.status}).`);
        return;
      }
      const data: unknown = await resp.json();
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!isValidTeamRun(data)) {
        setRunError("Specialist team run status response was malformed.");
        return;
      }
      setActiveRun(data);
    } catch {
      if (mountedRef.current && !controller.signal.aborted) {
        setRunError("Could not inspect team run due to a network error.");
      }
    } finally {
      if (mountedRef.current && !controller.signal.aborted) {
        setRunBusy(false);
      }
    }
  }, [bridge, activeRun]);

  const cancelActiveRun = useCallback(async () => {
    if (!activeRun) return;
    runControllerRef.current?.abort();
    const controller = new AbortController();
    runControllerRef.current = controller;
    setRunBusy(true);
    setRunError(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/teams/runs/${encodeURIComponent(activeRun.run_id)}/cancel`,
        { method: "POST", signal: controller.signal },
      );
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!resp.ok) {
        setRunError(`Could not cancel team run (HTTP ${resp.status}).`);
        return;
      }
      const data: unknown = await resp.json();
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!isValidTeamRun(data)) {
        setRunError("Specialist team cancel response was malformed.");
        return;
      }
      setActiveRun(data);
    } catch {
      if (mountedRef.current && !controller.signal.aborted) {
        setRunError("Could not cancel team run due to a network error.");
      }
    } finally {
      if (mountedRef.current && !controller.signal.aborted) {
        setRunBusy(false);
      }
    }
  }, [bridge, activeRun]);

  return (
    <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="specialist-team-panel">
      <div className="px-row-between">
        <h3 className="px-title">Specialist Team</h3>
        <div className="px-row-gap">
          {!mobileLocked && !error && roster ? (
            <PixelBadge tone={roster.delegation_enabled ? BadgeTone.Ready : BadgeTone.Off}>
              {roster.delegation_enabled ? "Delegation On" : "Delegation Off"}
            </PixelBadge>
          ) : null}
          <PixelButton variant={ButtonVariant.Ghost} disabled={loading} onClick={() => void loadRoster()}>
            <span>Refresh</span>
          </PixelButton>
        </div>
      </div>

      {mobileLocked === null || (loading && !roster && !error) ? (
        <div className="px-muted">Loading specialist team roster...</div>
      ) : mobileLocked ? (
        <div className="px-muted" data-testid="specialist-team-mobile-note">
          Specialist team configuration is managed on desktop/web.
        </div>
      ) : error ? (
        <div className="px-muted" role="alert">{error}</div>
      ) : roster ? (
        <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
          <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
            <PixelBadge tone={roster.validation.valid ? BadgeTone.Ready : BadgeTone.Blocked}>
              {roster.validation.valid ? "Least-Privilege Valid" : "Validation Issues"}
            </PixelBadge>
            <PixelBadge tone={BadgeTone.Off}>max {roster.max_children} children</PixelBadge>
          </div>
          <div className="px-editor-card" data-testid="specialist-team-run-controls">
            <div className="px-muted" data-testid="specialist-team-selected-roles" style={{ marginBottom: "6px" }}>
              Runnable roles ({runnableRoles.length}/{roster.manifest.roles.length}):{" "}
              {runnableRoles.map((r) => r.role_id).join(", ")}
            </div>
            <div className="px-row-between" style={{ gap: "8px", flexWrap: "wrap" }}>
              <input
                type="text"
                aria-label="Team run objective"
                data-testid="specialist-team-prompt-input"
                className="px-input"
                value={runPrompt}
                maxLength={4000}
                onChange={(e) => setRunPrompt(e.target.value)}
                placeholder="Objective for specialist team..."
                disabled={runBusy}
                style={{ flex: "1 1 200px" }}
              />
              <PixelButton
                variant={ButtonVariant.Primary}
                data-testid="specialist-team-run-btn"
                disabled={
                  runBusy
                  || !roster.delegation_enabled
                  || !roster.validation.valid
                  || !runPrompt.trim()
                  || (mutatingRunnableRoleIds.length > 0 && !approveMutating)
                }
                onClick={() => void startTeamRun()}
              >
                <span>Run Team</span>
              </PixelButton>
            </div>
            {mutatingRunnableRoleIds.length > 0 ? (
              <label className="px-muted" style={{ display: "flex", alignItems: "center", gap: "6px", marginTop: "6px" }}>
                <input
                  type="checkbox"
                  data-testid="specialist-team-approve-mutating"
                  checked={approveMutating}
                  onChange={(e) => setApproveMutating(e.target.checked)}
                  disabled={runBusy}
                />
                <span>Approve mutating role(s): {mutatingRunnableRoleIds.join(", ")}</span>
              </label>
            ) : null}
            {runError ? (
              <div className="px-muted" role="alert" data-testid="specialist-team-run-error">
                {runError}
              </div>
            ) : null}
            {activeRun ? (
              <div
                style={{ display: "flex", flexDirection: "column", gap: "6px", marginTop: "8px" }}
                data-testid="specialist-team-active-run"
              >
                <div className="px-row-between" style={{ flexWrap: "wrap", gap: "6px" }}>
                  <div className="px-row-gap">
                    <strong>Run {activeRun.run_id}</strong>
                    <PixelBadge tone={lineageBadgeTone(activeRun.status)}>
                      {activeRun.status}
                    </PixelBadge>
                    <PixelBadge tone={BadgeTone.Off}>
                      {activeRun.total_steps} steps · {activeRun.total_handoffs} handoffs
                    </PixelBadge>
                  </div>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Ghost}
                      data-testid="specialist-team-run-refresh-btn"
                      disabled={runBusy}
                      onClick={() => void refreshActiveRun()}
                    >
                      <span>Refresh Status</span>
                    </PixelButton>
                    {isActiveRunStatus(activeRun.status) ? (
                      <PixelButton
                        variant={ButtonVariant.Ghost}
                        data-testid="specialist-team-run-cancel-btn"
                        disabled={runBusy}
                        onClick={() => void cancelActiveRun()}
                      >
                        <span>Cancel Run</span>
                      </PixelButton>
                    ) : null}
                  </div>
                </div>
                {activeRun.error ? (
                  <div className="px-muted" role="alert">{activeRun.error}</div>
                ) : null}
                {activeRun.role_artifacts.length > 0 ? (
                  <ul className="px-list" data-testid="specialist-team-run-artifacts">
                    {activeRun.role_artifacts.map((art) => (
                      <li key={art.role_id} className="px-row-between">
                        <span className="px-muted">
                          {art.role_id}{art.output ? `: ${art.output}` : art.error ? `: ${art.error}` : ""}
                        </span>
                        <PixelBadge tone={lineageBadgeTone(art.status)}>{art.status}</PixelBadge>
                      </li>
                    ))}
                  </ul>
                ) : null}
                {activeRun.handoff_trace.length > 0 ? (
                  <ul className="px-list" data-testid="specialist-team-run-handoffs">
                    {activeRun.handoff_trace.map((entry) => (
                      <li key={`${entry.handoff_index}-${entry.from_role}-${entry.to_role}`} className="px-muted">
                        #{entry.handoff_index} {entry.from_role} → {entry.to_role}: {entry.reason}
                      </li>
                    ))}
                  </ul>
                ) : null}
              </div>
            ) : null}
          </div>
          <ul className="px-list">
            {roster.manifest.roles.map((role) => (
              <li key={role.role_id} className="px-list-item">
                <div className="px-row-between">
                  <strong>{role.role_id}</strong>
                  <div className="px-row-gap">
                    <PixelBadge tone={BadgeTone.Off}>{role.domain}</PixelBadge>
                    <PixelBadge tone={BadgeTone.Off}>max {role.max_steps} steps</PixelBadge>
                  </div>
                </div>
                <div className="px-muted">{role.description}</div>
                <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                  {role.allowed_tools.map((tool) => (
                    <PixelBadge key={tool} tone={BadgeTone.Off}>{tool}</PixelBadge>
                  ))}
                </div>
              </li>
            ))}
          </ul>
          {Array.isArray(roster.mcp_specialists) && roster.mcp_specialists.length > 0 ? (
            <div className="px-editor-card" data-testid="specialist-team-mcp">
              <strong>Connected MCP Specialists</strong>
              <ul className="px-list">
                {roster.mcp_specialists.filter(Boolean).map((item) => (
                  <li key={item.name} className="px-muted">{item.name}: {item.description}</li>
                ))}
              </ul>
            </div>
          ) : null}
          {Array.isArray(roster.manifest.handoffs) && roster.manifest.handoffs.length > 0 ? (
            <div className="px-editor-card">
              <strong>Handoff Rules</strong>
              <ul className="px-list">
                {roster.manifest.handoffs.filter(Boolean).map((h) => (
                  <li key={`${h.from_role}>${h.to_role}`} className="px-muted">
                    {h.from_role} → {h.to_role}: {h.reason}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {Array.isArray(roster.lineage) && roster.lineage.length > 0 ? (
            <div className="px-editor-card" data-testid="specialist-team-lineage">
              <strong>Recent Delegated Runs</strong>
              <ul className="px-list">
                {roster.lineage.filter(Boolean).map((run) => (
                  <li key={run.run_identity} className="px-row-between">
                    <span className="px-muted">{run.specialist || run.workflow_name} ({run.preset_id || run.tool_name || "child"})</span>
                    <PixelBadge tone={lineageBadgeTone(run.status)}>
                      {run.status}
                    </PixelBadge>
                  </li>
                ))}
              </ul>
            </div>
          ) : (
            <div className="px-muted">No recent delegated child turns recorded.</div>
          )}
        </div>
      ) : null}
    </PixelFrame>
  );
}
