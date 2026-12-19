import { useCallback, useEffect, useRef, useState } from "react";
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

function isValidRole(value: unknown): value is TeamRoleItem {
  if (!value || typeof value !== "object") return false;
  const r = value as Partial<TeamRoleItem>;
  return (
    typeof r.role_id === "string"
    && typeof r.preset_id === "string"
    && typeof r.domain === "string"
    && typeof r.description === "string"
    && Array.isArray(r.allowed_tools)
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
    && Array.isArray(c.manifest.roles)
    && c.manifest.roles.every(isValidRole)
    && c.validation
    && typeof c.validation.valid === "boolean"
    && (c.manifest.handoffs === undefined || Array.isArray(c.manifest.handoffs))
    && (c.lineage === undefined || Array.isArray(c.lineage))
    && (c.mcp_specialists === undefined || Array.isArray(c.mcp_specialists)),
  );
}

function lineageBadgeTone(status: string): BadgeTone {
  if (status === "succeeded") return BadgeTone.Ready;
  if (status === "failed" || status === "cancelled" || status === "degraded") return BadgeTone.Blocked;
  return BadgeTone.Off;
}

export interface SpecialistTeamPanelProps {
  bridge: SeraphHostBridge;
}

export function SpecialistTeamPanel({ bridge }: SpecialistTeamPanelProps) {
  const [roster, setRoster] = useState<SpecialistTeamRoster | null>(null);
  const [mobileLocked, setMobileLocked] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const mountedRef = useRef(true);
  const controllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      controllerRef.current?.abort();
    };
  }, []);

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
        setRoster(null);
        return;
      }
      const resp = await bridge.apiFetch("/api/agent/teams/roster", {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!resp.ok) {
        setRoster(null);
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
        setRoster(null);
        setError("Specialist team metadata is currently unavailable.");
        return;
      }
      setRoster(data);
    } catch {
      if (mountedRef.current && !controller.signal.aborted) {
        setRoster(null);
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
