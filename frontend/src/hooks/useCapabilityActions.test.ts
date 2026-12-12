import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useCapabilityActions, type CapabilityActionsInputs } from "./useCapabilityActions";
import { useChatStore } from "../stores/chatStore";
import type {
  CatalogItemInfo,
  McpServerInfo,
  SkillInfo,
} from "../components/cockpit/cockpitViewTypes";
import type { WorkflowInfo } from "../components/settings/workflowDraft";
import type { WorkflowRunRecord } from "../components/cockpit/inspector";

function mockResponse(data: unknown, ok = true, status = ok ? 200 : 500) {
  return { ok, status, json: async () => data };
}

function workflowInfo(overrides: Partial<WorkflowInfo> = {}): WorkflowInfo {
  return {
    name: "review-workflow",
    tool_name: "review",
    description: "Review workflow",
    inputs: {},
    requires_tools: [],
    requires_skills: [],
    user_invocable: true,
    enabled: true,
    step_count: 2,
    file_path: "workflows/review.yaml",
    policy_modes: [],
    execution_boundaries: [],
    risk_level: "medium",
    requires_approval: false,
    approval_behavior: "auto",
    ...overrides,
  };
}

function skillInfo(overrides: Partial<SkillInfo> = {}): SkillInfo {
  return { name: "writer", enabled: true, description: "Writing skill", ...overrides };
}

function mcpServerInfo(overrides: Partial<McpServerInfo> = {}): McpServerInfo {
  return { name: "docs", enabled: true, url: "http://localhost:9001/mcp", ...overrides };
}

function catalogItemInfo(overrides: Partial<CatalogItemInfo> = {}): CatalogItemInfo {
  return {
    name: "research-skill",
    catalog_id: "cat-research",
    type: "skill",
    description: "Research skill catalog item",
    installed: false,
    ...overrides,
  };
}

const fetchMock = vi.fn();

function makeInputs(overrides: Partial<CapabilityActionsInputs> = {}): CapabilityActionsInputs {
  return {
    skills: [],
    mcpServers: [],
    workflows: [],
    extensionPackages: [],
    catalogItems: [],
    starterPacks: [],
    toolPolicyMode: "balanced",
    mcpPolicyMode: "approval",
    refreshCockpit: vi.fn(async () => {}),
    appendOperatorFeed: vi.fn(),
    setOperatorStatus: vi.fn(),
    queueComposerDraft: vi.fn(),
    rememberDoctorPlan: vi.fn(),
    workflowRecoveryAuthority: vi.fn(() => ({
      allowed: true,
      reason: "",
      workflow: null,
      approval: null,
    })),
    activateStarterPack: vi.fn(async () => {}),
    handleExtensionLifecycleFailure: vi.fn(async () => false),
    ...overrides,
  };
}

beforeEach(() => {
  fetchMock.mockClear();
  fetchMock.mockImplementation(() => Promise.resolve(mockResponse({})));
  vi.stubGlobal("fetch", fetchMock);
  useChatStore.setState({ settingsPanelOpen: false });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  useChatStore.setState({ settingsPanelOpen: false });
});

describe("useCapabilityActions", () => {
  it("toggleWorkflow updates the workflow and records the outcome", async () => {
    const inputs = makeInputs();
    const { result } = renderHook(() => useCapabilityActions(inputs));

    await act(async () => {
      await result.current.toggleWorkflow(workflowInfo(), false);
    });
    const call = fetchMock.mock.calls.find(([input]) => String(input).includes("/api/workflows/review-workflow"));
    expect(call).toBeDefined();
    expect((call as unknown[])[1]).toMatchObject({ method: "PUT" });
    expect(inputs.refreshCockpit).toHaveBeenCalled();
    expect(inputs.setOperatorStatus).toHaveBeenCalledWith("review-workflow disabled");
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("review-workflow disabled", "success");

    fetchMock.mockImplementation(() => Promise.resolve(mockResponse({}, false)));
    await act(async () => {
      await result.current.toggleWorkflow(workflowInfo(), true);
    });
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("Failed to update workflow review-workflow", "failed");
  });

  it("runCapabilityActions blocks workflow repairs without recovery authority", async () => {
    const inputs = makeInputs({
      workflowRecoveryAuthority: vi.fn(() => ({
        allowed: false,
        reason: "needs approval",
        workflow: null,
        approval: null,
      })),
    });
    const { result } = renderHook(() => useCapabilityActions(inputs));

    await act(async () => {
      await result.current.runCapabilityActions(
        [{ type: "toggle_skill", label: "Enable writer", name: "writer" }],
        "review repair",
        workflowInfo() as unknown as WorkflowRunRecord,
      );
    });
    expect(inputs.setOperatorStatus).toHaveBeenCalledWith("Workflow repair blocked review repair: needs approval.");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("runCapabilityActions reports when no safe repair actions are available", async () => {
    const inputs = makeInputs();
    const { result } = renderHook(() => useCapabilityActions(inputs));

    await act(async () => {
      await result.current.runCapabilityActions([], "docs repair");
    });
    expect(inputs.setOperatorStatus).toHaveBeenCalledWith("No safe repair actions available for docs repair");
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("No safe repair actions available for docs repair", "failed");
  });

  it("runCapabilityActions requires step-by-step execution for mixed high-risk batches", async () => {
    const inputs = makeInputs();
    const { result } = renderHook(() => useCapabilityActions(inputs));

    await act(async () => {
      await result.current.runCapabilityActions([
        { type: "toggle_skill", label: "Enable writer", name: "writer" },
        { type: "enable_extension", label: "Enable Research Pack", name: "pkg-1" },
      ], "pack repair");
    });
    expect(inputs.setOperatorStatus).toHaveBeenCalledWith("pack repair requires step-by-step execution");
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith(
      expect.stringContaining("pack repair requires step-by-step execution"),
      "info",
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("runCapabilityActions applies a single supported action and records success", async () => {
    const inputs = makeInputs({ toolPolicyMode: "safe" });
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/settings/tool-policy-mode")) return Promise.resolve(mockResponse({ mode: "balanced" }));
      return Promise.resolve(mockResponse({}));
    });
    const { result } = renderHook(() => useCapabilityActions(inputs));

    await act(async () => {
      await result.current.runCapabilityActions(
        [{ type: "set_tool_policy", label: "Set balanced policy", mode: "balanced" }],
        "policy repair",
      );
    });
    expect(inputs.setOperatorStatus).toHaveBeenCalledWith("policy repair repair sequence applied");
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("policy repair repair sequence applied", "success");
  });

  it("runCapabilityAction dispatches skill toggles, workflow drafts and settings actions", async () => {
    const inputs = makeInputs({ skills: [skillInfo()], workflows: [workflowInfo()] });
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/skills/writer")) return Promise.resolve(mockResponse({}));
      return Promise.resolve(mockResponse({}));
    });
    const { result } = renderHook(() => useCapabilityActions(inputs));

    let handled = false;
    await act(async () => {
      handled = await result.current.runCapabilityAction({ type: "toggle_skill", label: "Disable writer", name: "writer" });
    });
    expect(handled).toBe(true);
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("writer disabled", "success");

    await act(async () => {
      await result.current.runCapabilityAction({ type: "draft_workflow", label: "Draft review", name: "review-workflow" });
    });
    expect(inputs.queueComposerDraft).toHaveBeenCalled();

    await act(async () => {
      await result.current.runCapabilityAction({ type: "open_settings", label: "Open settings" });
    });
    expect(useChatStore.getState().settingsPanelOpen).toBe(true);
  });

  it("updateToolPolicy skips unchanged modes and updates changed ones", async () => {
    const inputs = makeInputs({ toolPolicyMode: "balanced" });
    const { result } = renderHook(() => useCapabilityActions(inputs));

    await act(async () => {
      await result.current.updateToolPolicy("balanced");
    });
    expect(fetchMock).not.toHaveBeenCalled();

    fetchMock.mockImplementation(() => Promise.resolve(mockResponse({ mode: "full" })));
    await act(async () => {
      await result.current.updateToolPolicy("full");
    });
    const call = fetchMock.mock.calls.find(([input]) => String(input).includes("/api/settings/tool-policy-mode"));
    expect(call).toBeDefined();
    expect(inputs.setOperatorStatus).toHaveBeenCalledWith("Tool policy set to full");
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("Tool policy set to full", "success");
  });

  it("enableExtensionPackage routes failures through the lifecycle approval handler", async () => {
    const approvalInputs = makeInputs({
      handleExtensionLifecycleFailure: vi.fn(async () => true),
    });
    fetchMock.mockImplementation(() => Promise.resolve(mockResponse({}, false)));
    const approvalHook = renderHook(() => useCapabilityActions(approvalInputs));

    let enabled = true;
    await act(async () => {
      enabled = await approvalHook.result.current.enableExtensionPackage("pkg-1", "Research Pack");
    });
    expect(enabled).toBe(false);
    expect(approvalInputs.handleExtensionLifecycleFailure).toHaveBeenCalled();
    expect(approvalInputs.appendOperatorFeed).not.toHaveBeenCalledWith("Failed to enable extension Research Pack", "failed");

    const plainInputs = makeInputs({ handleExtensionLifecycleFailure: vi.fn(async () => false) });
    const plainHook = renderHook(() => useCapabilityActions(plainInputs));
    await act(async () => {
      await plainHook.result.current.enableExtensionPackage("pkg-1", "Research Pack");
    });
    expect(plainInputs.appendOperatorFeed).toHaveBeenCalledWith("Failed to enable extension Research Pack", "failed");
  });

  it("toggleMcpServer uses the connector endpoint for packaged servers", async () => {
    const inputs = makeInputs({
      mcpServers: [mcpServerInfo({ source: "extension", extension_id: "pkg-1", extension_reference: "mcp/docs.yaml" })],
    });
    const { result } = renderHook(() => useCapabilityActions(inputs));

    await act(async () => {
      await result.current.toggleMcpServer(inputs.mcpServers[0]);
    });
    const call = fetchMock.mock.calls.find(([input]) => String(input).includes("/api/extensions/pkg-1/connectors/enabled"));
    expect(call).toBeDefined();
    expect((call as unknown[])[1]).toMatchObject({ method: "POST" });

    const plainInputs = makeInputs({ mcpServers: [mcpServerInfo()] });
    const plainHook = renderHook(() => useCapabilityActions(plainInputs));
    await act(async () => {
      await plainHook.result.current.toggleMcpServer(plainInputs.mcpServers[0]);
    });
    const plainCall = fetchMock.mock.calls.find(([input]) => String(input).includes("/api/mcp/servers/docs"));
    expect(plainCall).toBeDefined();
    expect((plainCall as unknown[])[1]).toMatchObject({ method: "PUT" });
  });

  it("testMcpServer reports ok and degraded results", async () => {
    const inputs = makeInputs({ mcpServers: [mcpServerInfo()] });
    fetchMock.mockImplementation(() => Promise.resolve(mockResponse({ status: "ok", tool_count: 3 })));
    const { result } = renderHook(() => useCapabilityActions(inputs));

    await act(async () => {
      await result.current.testMcpServer(inputs.mcpServers[0]);
    });
    expect(inputs.setOperatorStatus).toHaveBeenCalledWith("docs: OK — 3 tools");
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("docs: OK — 3 tools", "success");
    expect(inputs.refreshCockpit).toHaveBeenCalled();

    fetchMock.mockImplementation(() => Promise.resolve(mockResponse({ status: "auth_required", message: "needs auth" })));
    await act(async () => {
      await result.current.testMcpServer(inputs.mcpServers[0]);
    });
    expect(inputs.setOperatorStatus).toHaveBeenCalledWith("needs auth");
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("docs: auth_required", "info");
  });

  it("installCatalogItem records the doctor plan and installs the item", async () => {
    const inputs = makeInputs({ catalogItems: [catalogItemInfo()] });
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/catalog/install/cat-research")) return Promise.resolve(mockResponse({}));
      return Promise.resolve(mockResponse({}));
    });
    const { result } = renderHook(() => useCapabilityActions(inputs));

    await act(async () => {
      await result.current.installCatalogItem(inputs.catalogItems[0]);
    });
    expect(inputs.rememberDoctorPlan).toHaveBeenCalledWith(expect.objectContaining({
      label: "research-skill",
      source: "catalog skill",
    }));
    const call = fetchMock.mock.calls.find(([input]) => String(input).includes("/api/catalog/install/cat-research"));
    expect(call).toBeDefined();
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("research-skill installed", "success");
  });
});