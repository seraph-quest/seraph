// Capability palette overlay of the cockpit (#1516): split out of CockpitView so
// it re-renders only when its own props change. Behaviour and DOM are unchanged.
import { useMemo } from "react";
import type {
  CapabilityAction,
  CapabilityRecommendation,
  CatalogItemInfo,
  McpServerInfo,
  OperatorEntity,
  RunbookInfo,
  SkillInfo,
  StarterPackInfo,
  ToolInfo,
} from "./cockpitViewTypes";
import type { WorkflowInfo } from "../settings/workflowDraft";
import type { CoachRecord } from "../../lib/coachContracts";

export interface CommandPaletteProps {
  onClose: () => void;
  query: string;
  onQueryChange: (value: string) => void;
  capabilityRecommendations: CapabilityRecommendation[];
  operatorRunbooks: RunbookInfo[];
  operatorMacros: RunbookInfo[];
  starterPacks: StarterPackInfo[];
  workflows: WorkflowInfo[];
  skills: SkillInfo[];
  mcpServers: McpServerInfo[];
  tools: ToolInfo[];
  catalogItems: CatalogItemInfo[];
  executeRunbook: (runbook: RunbookInfo) => Promise<void>;
  queueComposerDraft: (message: string) => void;
  runCapabilityAction: (action: CapabilityAction | null | undefined) => Promise<boolean>;
  /** Coach records matching the query (#1475); listed above the capability items. */
  coachRecords?: CoachRecord[];
  onOpenCoachRecord?: (recordId: string) => void;
}

export function CommandPalette({
  onClose,
  query,
  onQueryChange,
  capabilityRecommendations,
  operatorRunbooks,
  operatorMacros,
  starterPacks,
  workflows,
  skills,
  mcpServers,
  tools,
  catalogItems,
  executeRunbook,
  queueComposerDraft,
  runCapabilityAction,
  coachRecords,
  onOpenCoachRecord,
}: CommandPaletteProps) {
    const paletteItems = useMemo(() => {
      const normalizedQuery = query.trim().toLowerCase();
      const items: Array<{
        id: string;
        kind: string;
        label: string;
        detail: string;
        action?: CapabilityAction | null;
        draft?: string | null;
        entity?: OperatorEntity | null;
      }> = [];

      capabilityRecommendations.forEach((item) => {
        items.push({
          id: `recommendation:${item.id}`,
          kind: "recommendation",
          label: item.label,
          detail: item.description,
          action: item.action ?? null,
        });
      });
      operatorRunbooks.forEach((item) => {
        items.push({
          id: `runbook:${item.id}`,
          kind: "runbook",
          label: item.label,
          detail: `${item.availability ?? "unknown"} · ${item.description}${item.blocking_reasons?.length ? ` · ${item.blocking_reasons.join(", ")}` : ""}`,
          action: item.action ?? null,
          draft: item.command,
        });
      });
      operatorMacros.forEach((item) => {
        items.push({
          id: `macro:${item.id}`,
          kind: "macro",
          label: item.label,
          detail: `saved runbook · ${item.availability ?? "unknown"} · ${item.description}`,
          action: item.action ?? null,
          draft: item.command,
        });
      });
      starterPacks.forEach((pack) => {
        items.push({
          id: `starter-pack:${pack.name}`,
          kind: "starter pack",
          label: pack.label,
          detail: `${pack.availability} · ${pack.description}${pack.blocked_skills[0] ? ` · blocked skill ${pack.blocked_skills[0].name}` : pack.blocked_workflows[0] ? ` · blocked workflow ${pack.blocked_workflows[0].name}` : ""}`,
          action: { type: "activate_starter_pack", label: "Activate pack", name: pack.name },
        });
      });
      workflows.forEach((workflow) => {
        items.push({
          id: `workflow:${workflow.name}`,
          kind: "workflow",
          label: workflow.name,
          detail: `${workflow.is_available === false ? "blocked" : "ready"} · ${workflow.description}${workflow.missing_tools?.length ? ` · tools ${workflow.missing_tools.join(", ")}` : ""}${workflow.missing_skills?.length ? ` · skills ${workflow.missing_skills.join(", ")}` : ""}`,
          action: workflow.is_available === false
            ? workflow.missing_skills?.[0]
              ? { type: "open_settings", label: "Open settings", target: "workflows" }
              : null
            : { type: "draft_workflow", label: "Draft workflow", name: workflow.name },
        });
      });
      skills.forEach((skill) => {
        items.push({
          id: `skill:${skill.name}`,
          kind: "skill",
          label: skill.name,
          detail: `${skill.availability ?? (skill.enabled ? "ready" : "disabled")} · ${skill.description ?? ""}`.trim(),
          action: skill.recommended_actions?.[0] ?? null,
        });
      });
      mcpServers.forEach((server) => {
        items.push({
          id: `mcp:${server.name}`,
          kind: "mcp",
          label: server.name,
          detail: `${server.availability ?? "unknown"} · ${server.status ?? "unknown"}`,
          action: server.recommended_actions?.[0] ?? { type: "test_mcp_server", label: "Test connection", name: server.name },
        });
      });
      tools.forEach((tool) => {
        items.push({
          id: `tool:${tool.name}`,
          kind: "tool",
          label: tool.name,
          detail: `${tool.availability ?? "unknown"} · ${tool.description ?? ""}`.trim(),
          action: tool.recommended_actions?.[0] ?? null,
        });
      });
      catalogItems.forEach((item) => {
        if (item.installed && !item.update_available) return;
        if (item.type === "extension_pack" && item.status && item.status !== "ready") return;
        const itemKind = item.type === "extension_pack"
          ? (item.installed && item.update_available ? "update pack" : "install pack")
          : `install ${item.type}`;
        const detailParts = [item.description];
        if (item.missing_tools?.length) detailParts.push(`missing tools ${item.missing_tools.join(", ")}`);
        if (item.type === "extension_pack" && item.contribution_types?.length) {
          detailParts.push(item.contribution_types.join(", "));
        }
        items.push({
          id: `catalog:${item.type}:${item.name}`,
          kind: itemKind,
          label: item.name,
          detail: detailParts.filter(Boolean).join(" · "),
          action: item.recommended_actions?.[0] ?? { type: "install_catalog_item", label: item.installed && item.update_available ? "Update" : "Install", name: item.catalog_id ?? item.name },
        });
      });

      if (!query) return items.slice(0, 40);
      return items.filter((item) => `${item.kind} ${item.label} ${item.detail}`.toLowerCase().includes(normalizedQuery)).slice(0, 40);
    }, [
      capabilityRecommendations,
      operatorRunbooks,
      starterPacks,
      workflows,
      skills,
      mcpServers,
      tools,
      catalogItems,
      operatorMacros,
      query,
    ]);

  return (
            <div className="cockpit-overlay-backdrop" onClick={onClose}>
              <section
                className="cockpit-palette"
                onClick={(event) => event.stopPropagation()}
                aria-label="Capability palette"
              >
                <div className="cockpit-window-header">
                  <div className="cockpit-window-header-main">
                    <div className="cockpit-window-title">Capability palette</div>
                    <div className="cockpit-window-meta">
                      keyboard-first launcher for capabilities, installs, repairs, and runbooks
                    </div>
                  </div>
                  <div className="cockpit-window-controls">
                    <div className="cockpit-window-meta">Shift+K / Ctrl+K</div>
                    <button
                      type="button"
                      className="cockpit-window-control cockpit-window-control--close"
                      title="Close capability palette"
                      aria-label="Close capability palette"
                      onClick={onClose}
                    >
                      x
                    </button>
                  </div>
                </div>
                <div className="cockpit-palette-body">
                  <input
                    type="text"
                    value={query}
                    onChange={(event) => onQueryChange(event.target.value)}
                    className="cockpit-input"
                    placeholder="Search commands, workflows, starter packs, installs, repairs..."
                    autoFocus
                  />
                  <div className="cockpit-list cockpit-list--palette">
                    {coachRecords?.map((record) => (
                      <div key={record.id} className="cockpit-row">
                        <div className="cockpit-row-header"><span className="cockpit-role">{record.title}</span><span className="cockpit-row-age">Coach record</span></div>
                        <button className="cockpit-feedback-button" onClick={() => onOpenCoachRecord?.(record.id)}>Open record</button>
                      </div>
                    ))}
                    {paletteItems.map((item) => (
                      <div key={item.id} className="cockpit-row">
                        <div className="cockpit-row-header">
                          <span className="cockpit-role">{item.label}</span>
                          <span className="cockpit-row-age">{item.kind}</span>
                        </div>
                        <div className="cockpit-row-body">{item.detail}</div>
                        <div className="cockpit-feedback-row">
                          {item.draft && (
                            <button
                              className="cockpit-feedback-button"
                              onClick={() => {
                                const runbook = operatorRunbooks.find((entry) => `runbook:${entry.id}` === item.id)
                                  ?? operatorMacros.find((entry) => `macro:${entry.id}` === item.id);
                                if (runbook) {
                                  void executeRunbook(runbook);
                                } else {
                                  queueComposerDraft(item.draft!);
                                }
                                onClose();
                              }}
                            >
                              Draft
                            </button>
                          )}
                          {item.action && (
                            <button
                              className="cockpit-feedback-button"
                              onClick={() => void runCapabilityAction(item.action)}
                            >
                              {item.action.label}
                            </button>
                          )}
                        </div>
                      </div>
                    ))}
                    {paletteItems.length === 0 && !coachRecords?.length && (
                      <div className="cockpit-empty">No matching capabilities or repair actions.</div>
                    )}
                  </div>
                </div>
              </section>
            </div>
  );
}
