import { useChatStore } from "../stores/chatStore";
import { API_URL } from "../config/constants";
import { apiFetch } from "../lib/api";
import { buildWorkflowDraft, type WorkflowInfo } from "../components/settings/workflowDraft";
import type { WorkflowRunRecord } from "../components/cockpit/inspector";
import { formatCapabilityAction } from "../components/cockpit/cockpitViewHelpers";
import { formatOperatorMode } from "../components/cockpit/cockpitViewShared";
import { isLowRiskBatchCapabilityAction, SUPPORTED_CAPABILITY_ACTION_TYPES } from "../components/cockpit/capabilityActionConstants";
import type {
  CapabilityAction,
  CatalogItemInfo,
  DoctorPlanRecord,
  ExtensionPackageInfo,
  McpPolicyMode,
  McpServerInfo,
  PendingApproval,
  SkillInfo,
  StarterPackInfo,
  ToolPolicyMode,
} from "../components/cockpit/cockpitViewTypes";

export interface CapabilityActionsInputs {
  skills: SkillInfo[];
  mcpServers: McpServerInfo[];
  workflows: WorkflowInfo[];
  extensionPackages: ExtensionPackageInfo[];
  catalogItems: CatalogItemInfo[];
  starterPacks: StarterPackInfo[];
  toolPolicyMode: ToolPolicyMode | "unknown";
  mcpPolicyMode: McpPolicyMode | "unknown";
  refreshCockpit: (isCancelled?: () => boolean) => Promise<void>;
  appendOperatorFeed: (summary: string, status: "info" | "success" | "failed") => void;
  setOperatorStatus: (value: string | null) => void;
  queueComposerDraft: (message: string) => void;
  rememberDoctorPlan: (plan: Omit<DoctorPlanRecord, "id" | "createdAt">) => void;
  workflowRecoveryAuthority: (
    workflow: WorkflowRunRecord | null | undefined,
  ) => {
    allowed: boolean;
    reason: string;
    workflow: WorkflowRunRecord | null;
    approval: PendingApproval | null;
  };
  activateStarterPack: (pack: StarterPackInfo) => Promise<void>;
  handleExtensionLifecycleFailure: (
    payload: unknown,
    fallbackMessage: string,
    setStatus: (value: string) => void,
  ) => Promise<boolean>;
}

export interface CapabilityActions {
  toggleWorkflow: (workflow: WorkflowInfo, enabled: boolean) => Promise<void>;
  installCatalogItem: (item: CatalogItemInfo) => Promise<void>;
  sendTestNativeNotification: () => Promise<void>;
  runCapabilityActions: (
    actions: CapabilityAction[],
    label: string,
    workflow?: WorkflowRunRecord | null,
  ) => Promise<void>;
  runCapabilityAction: (action: CapabilityAction | null | undefined) => Promise<boolean>;
  updateToolPolicy: (mode: ToolPolicyMode) => Promise<void>;
  updateMcpPolicy: (mode: McpPolicyMode) => Promise<void>;
  toggleSkill: (skill: SkillInfo) => Promise<void>;
  enableExtensionPackage: (extensionId: string, displayName?: string) => Promise<boolean>;
  toggleMcpServer: (server: McpServerInfo) => Promise<void>;
  testMcpServer: (server: McpServerInfo) => Promise<void>;
}

export function useCapabilityActions({
  skills,
  mcpServers,
  workflows,
  extensionPackages,
  catalogItems,
  starterPacks,
  toolPolicyMode,
  mcpPolicyMode,
  refreshCockpit,
  appendOperatorFeed,
  setOperatorStatus,
  queueComposerDraft,
  rememberDoctorPlan,
  workflowRecoveryAuthority,
  activateStarterPack,
  handleExtensionLifecycleFailure,
}: CapabilityActionsInputs): CapabilityActions {
  const setSettingsPanelOpen = useChatStore((s) => s.setSettingsPanelOpen);


  async function toggleWorkflow(workflow: WorkflowInfo, enabled: boolean) {
    setOperatorStatus(`${enabled ? "Enabling" : "Disabling"} ${workflow.name}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/workflows/${workflow.name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      if (!response.ok) {
        setOperatorStatus(`Failed to update ${workflow.name}`);
        appendOperatorFeed(`Failed to update workflow ${workflow.name}`, "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`${workflow.name} ${enabled ? "enabled" : "disabled"}`);
      appendOperatorFeed(`${workflow.name} ${enabled ? "enabled" : "disabled"}`, "success");
    } catch {
      setOperatorStatus(`Failed to update ${workflow.name}`);
      appendOperatorFeed(`Failed to update workflow ${workflow.name}`, "failed");
    }
  }

  async function installCatalogItem(item: CatalogItemInfo) {
    setOperatorStatus(`Installing ${item.name}...`);
    rememberDoctorPlan({
      label: item.name,
      source: `catalog ${item.type}`,
      availability: item.installed ? "installed" : "missing",
      blockingReasons: item.missing_tools?.length ? [`missing tools: ${item.missing_tools.join(", ")}`] : [],
      autorepairActions: [],
      recommendedActions: item.recommended_actions ?? [],
      manualActions: item.recommended_actions ?? [],
      appliedActions: [],
      command: null,
      riskLevel: null,
      executionBoundaries: [],
    });
    try {
      const identifier = item.catalog_id ?? item.name;
      const response = await apiFetch(`${API_URL}/api/catalog/install/${encodeURIComponent(identifier)}`, {
        method: "POST",
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        setOperatorStatus(payload?.detail || `Failed to install ${item.name}`);
        appendOperatorFeed(`Failed to install ${item.name}`, "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`${item.name} installed`);
      appendOperatorFeed(`${item.name} installed`, "success");
    } catch {
      setOperatorStatus(`Failed to install ${item.name}`);
      appendOperatorFeed(`Failed to install ${item.name}`, "failed");
    }
  }

  async function sendTestNativeNotification() {
    setOperatorStatus("Sending native notification test...");
    try {
      const response = await apiFetch(`${API_URL}/api/observer/notifications/test`, {
        method: "POST",
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        setOperatorStatus(payload?.detail || "Failed to send native test notification");
        appendOperatorFeed("Failed to send native test notification", "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`Queued native test: ${payload?.title ?? "Seraph test notification"}`);
      appendOperatorFeed("Queued native test notification", "success");
    } catch {
      setOperatorStatus("Failed to send native test notification");
      appendOperatorFeed("Failed to send native test notification", "failed");
    }
  }

  async function runCapabilityActions(
    actions: CapabilityAction[],
    label: string,
    workflow?: WorkflowRunRecord | null,
  ) {
    if (workflow) {
      const authority = workflowRecoveryAuthority(workflow);
      if (!authority.allowed) {
        setOperatorStatus(`Workflow repair blocked ${label}: ${authority.reason}.`);
        return;
      }
    }
    const allowedActions = actions.filter((action) => SUPPORTED_CAPABILITY_ACTION_TYPES.has(action.type));
    if (allowedActions.length === 0) {
      setOperatorStatus(`No safe repair actions available for ${label}`);
      appendOperatorFeed(`No safe repair actions available for ${label}`, "failed");
      return;
    }
    const requiresStepByStepExecution = (
      allowedActions.length > 1
      && allowedActions.some((action) => !isLowRiskBatchCapabilityAction(action))
    );
    if (requiresStepByStepExecution) {
      const actionSummary = allowedActions.map((action) => formatCapabilityAction(action)).join(" · ");
      setOperatorStatus(`${label} requires step-by-step execution`);
      appendOperatorFeed(
        `${label} requires step-by-step execution: ${actionSummary}`,
        "info",
      );
      return;
    }
    setOperatorStatus(`Repairing ${label}...`);
    let completed = true;
    for (const action of allowedActions) {
      const result = await runCapabilityAction(action);
      completed = completed && result;
    }
    if (!completed) {
      return;
    }
    setOperatorStatus(`${label} repair sequence applied`);
    appendOperatorFeed(`${label} repair sequence applied`, "success");
  }

  async function runCapabilityAction(action: CapabilityAction | null | undefined): Promise<boolean> {
    if (!action) return false;
    switch (action.type) {
      case "enable_extension":
        if (action.name) return enableExtensionPackage(action.name, typeof action.target === "string" ? action.target : undefined);
        return false;
      case "toggle_skill": {
        const skill = skills.find((item) => item.name === action.name);
        if (skill) await toggleSkill(skill);
        return true;
      }
      case "toggle_workflow": {
        const workflow = workflows.find((item) => item.name === action.name);
        if (workflow) await toggleWorkflow(workflow, Boolean(action.enabled));
        return true;
      }
      case "toggle_mcp_server": {
        const server = mcpServers.find((item) => item.name === action.name);
        if (server) await toggleMcpServer(server);
        return true;
      }
      case "test_mcp_server": {
        const server = mcpServers.find((item) => item.name === action.name);
        if (server) await testMcpServer(server);
        return true;
      }
      case "test_native_notification":
        await sendTestNativeNotification();
        return true;
      case "set_tool_policy":
        if (action.mode === "safe" || action.mode === "balanced" || action.mode === "full") {
          await updateToolPolicy(action.mode);
        }
        return true;
      case "set_mcp_policy":
        if (action.mode === "disabled" || action.mode === "approval" || action.mode === "full") {
          await updateMcpPolicy(action.mode);
        }
        return true;
      case "install_catalog_item": {
        const item = catalogItems.find((entry) => entry.name === action.name || entry.catalog_id === action.name);
        if (item) await installCatalogItem(item);
        return true;
      }
      case "activate_starter_pack": {
        const pack = starterPacks.find((entry) => entry.name === action.name);
        if (pack) await activateStarterPack(pack);
        return true;
      }
      case "draft_workflow": {
        const workflow = workflows.find((entry) => entry.name === action.name);
        if (workflow) queueComposerDraft(buildWorkflowDraft(workflow));
        return true;
      }
      case "open_settings":
        setSettingsPanelOpen(true);
        return true;
      default:
        return false;
    }
  }

  async function updateToolPolicy(mode: ToolPolicyMode) {
    if (toolPolicyMode === mode) return;
    setOperatorStatus(`Setting tool policy to ${formatOperatorMode(mode)}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/settings/tool-policy-mode`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      });
      if (!response.ok) {
        setOperatorStatus("Failed to update tool policy");
        appendOperatorFeed("Failed to update tool policy", "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`Tool policy set to ${formatOperatorMode(mode)}`);
      appendOperatorFeed(`Tool policy set to ${formatOperatorMode(mode)}`, "success");
    } catch {
      setOperatorStatus("Failed to update tool policy");
      appendOperatorFeed("Failed to update tool policy", "failed");
    }
  }

  async function updateMcpPolicy(mode: McpPolicyMode) {
    if (mcpPolicyMode === mode) return;
    setOperatorStatus(`Setting MCP policy to ${formatOperatorMode(mode)}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/settings/mcp-policy-mode`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      });
      if (!response.ok) {
        setOperatorStatus("Failed to update MCP policy");
        appendOperatorFeed("Failed to update MCP policy", "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`MCP policy set to ${formatOperatorMode(mode)}`);
      appendOperatorFeed(`MCP policy set to ${formatOperatorMode(mode)}`, "success");
    } catch {
      setOperatorStatus("Failed to update MCP policy");
      appendOperatorFeed("Failed to update MCP policy", "failed");
    }
  }

  async function toggleSkill(skill: SkillInfo) {
    setOperatorStatus(`${skill.enabled ? "Disabling" : "Enabling"} ${skill.name}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/skills/${skill.name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !skill.enabled }),
      });
      if (!response.ok) {
        setOperatorStatus(`Failed to update ${skill.name}`);
        appendOperatorFeed(`Failed to update skill ${skill.name}`, "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`${skill.name} ${skill.enabled ? "disabled" : "enabled"}`);
      appendOperatorFeed(`${skill.name} ${skill.enabled ? "disabled" : "enabled"}`, "success");
    } catch {
      setOperatorStatus(`Failed to update ${skill.name}`);
      appendOperatorFeed(`Failed to update skill ${skill.name}`, "failed");
    }
  }

  async function enableExtensionPackage(extensionId: string, displayName?: string): Promise<boolean> {
    const extensionPackage = extensionPackages.find((item) => item.id === extensionId);
    const label = displayName ?? extensionPackage?.display_name ?? extensionId;
    setOperatorStatus(`Enabling ${label}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/${encodeURIComponent(extensionId)}/enable`, {
        method: "POST",
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const approvalHandled = await handleExtensionLifecycleFailure(
          payload,
          `Failed to enable ${label}`,
          setOperatorStatus,
        );
        if (!approvalHandled) {
          appendOperatorFeed(`Failed to enable extension ${label}`, "failed");
        }
        return false;
      }
      await refreshCockpit();
      setOperatorStatus(`${label} enabled`);
      appendOperatorFeed(`${label} enabled`, "success");
      return true;
    } catch {
      setOperatorStatus(`Failed to enable ${label}`);
      appendOperatorFeed(`Failed to enable extension ${label}`, "failed");
      return false;
    }
  }

  async function toggleMcpServer(server: McpServerInfo) {
    setOperatorStatus(`${server.enabled ? "Disabling" : "Enabling"} ${server.name}...`);
    try {
      const packagedServer = server.source === "extension" && !!server.extension_id && !!server.extension_reference;
      const response = await apiFetch(
        packagedServer
          ? `${API_URL}/api/extensions/${encodeURIComponent(server.extension_id ?? "")}/connectors/enabled`
          : `${API_URL}/api/mcp/servers/${server.name}`,
        packagedServer
          ? {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reference: server.extension_reference, enabled: !server.enabled }),
          }
          : {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: !server.enabled }),
          },
      );
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const approvalHandled = await handleExtensionLifecycleFailure(
          payload,
          `Failed to update ${server.name}`,
          setOperatorStatus,
        );
        if (!approvalHandled) {
          appendOperatorFeed(`Failed to update MCP ${server.name}`, "failed");
        }
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`${server.name} ${server.enabled ? "disabled" : "enabled"}`);
      appendOperatorFeed(`${server.name} ${server.enabled ? "disabled" : "enabled"}`, "success");
    } catch {
      setOperatorStatus(`Failed to update ${server.name}`);
      appendOperatorFeed(`Failed to update MCP ${server.name}`, "failed");
    }
  }

  async function testMcpServer(server: McpServerInfo) {
    setOperatorStatus(`Testing ${server.name}...`);
    try {
      const packagedServer = server.source === "extension" && !!server.extension_id && !!server.extension_reference;
      const response = await apiFetch(
        packagedServer
          ? `${API_URL}/api/extensions/${encodeURIComponent(server.extension_id ?? "")}/connectors/test`
          : `${API_URL}/api/mcp/servers/${server.name}/test`,
        packagedServer
          ? {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reference: server.extension_reference }),
          }
          : { method: "POST" },
      );
      const payload = await response.json();
      if (!response.ok) {
        setOperatorStatus(payload.detail || `${server.name} test failed`);
        appendOperatorFeed(`${server.name} test failed`, "failed");
        return;
      }
      if (payload.status === "ok") {
        setOperatorStatus(`${server.name}: OK — ${payload.tool_count} tools`);
        appendOperatorFeed(`${server.name}: OK — ${payload.tool_count} tools`, "success");
      } else {
        setOperatorStatus(payload.message || `${server.name}: ${payload.status}`);
        appendOperatorFeed(`${server.name}: ${payload.status}`, "info");
      }
      await refreshCockpit();
    } catch {
      setOperatorStatus(`${server.name}: connection failed`);
      appendOperatorFeed(`${server.name}: connection failed`, "failed");
    }
  }

  return {
    toggleWorkflow,
    installCatalogItem,
    sendTestNativeNotification,
    runCapabilityActions,
    runCapabilityAction,
    updateToolPolicy,
    updateMcpPolicy,
    toggleSkill,
    enableExtensionPackage,
    toggleMcpServer,
    testMcpServer,
  };
}
