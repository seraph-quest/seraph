import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  useExtensionStudio,
  useExtensionStudioOpenRefresh,
  useExtensionStudioSelectionEffects,
  type ExtensionStudioInputs,
} from "./useExtensionStudio";

// CockpitView runs the studio's effects through these two hooks (#1529); the hook under test
// is the same composition, in the same order.
function useStudioWithEffects(inputs: ExtensionStudioInputs) {
  const studio = useExtensionStudio(inputs);
  useExtensionStudioOpenRefresh(studio, inputs.refreshCockpit);
  useExtensionStudioSelectionEffects(studio);
  return studio;
}
import type {
  ExtensionPackageInfo,
  ExtensionStudioFileInfo,
  McpServerInfo,
  SkillInfo,
} from "../components/cockpit/cockpitViewTypes";
import type { WorkflowInfo } from "../components/settings/workflowDraft";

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
  return {
    name: "writer",
    enabled: true,
    description: "Writing skill",
    ...overrides,
  };
}

function mcpServerInfo(overrides: Partial<McpServerInfo> = {}): McpServerInfo {
  return {
    name: "docs",
    enabled: true,
    url: "http://localhost:9001/mcp",
    ...overrides,
  };
}

function studioFile(overrides: Partial<ExtensionStudioFileInfo> = {}): ExtensionStudioFileInfo {
  return {
    key: "skills/writer.yaml",
    role: "contribution",
    reference: "skills/writer.yaml",
    label: "writer",
    display_type: "skill",
    name: "writer",
    format: "yaml",
    editable: true,
    save_supported: true,
    validation_supported: true,
    loaded: true,
    ...overrides,
  };
}

function extensionPackageInfo(overrides: Partial<ExtensionPackageInfo> = {}): ExtensionPackageInfo {
  return {
    id: "pkg-1",
    display_name: "Research Pack",
    version: "1.0.0",
    kind: "capability-pack",
    trust: "reviewed",
    source: "workspace",
    location: "workspace",
    status: "ready",
    issues: [],
    load_errors: [],
    toggle_targets: [],
    toggleable_contribution_types: [],
    passive_contribution_types: [],
    enable_supported: true,
    disable_supported: true,
    removable: true,
    enabled_scope: "extension",
    configurable: true,
    metadata_supported: true,
    config_scope: "extension",
    config: {},
    contributions: [],
    studio_files: [studioFile()],
    ...overrides,
  };
}

const fetchMock = vi.fn();

function makeInputs(overrides: Partial<ExtensionStudioInputs> = {}): ExtensionStudioInputs {
  return {
    skills: [],
    mcpServers: [],
    workflows: [],
    extensionPackages: [],
    refreshCockpit: vi.fn(async () => {}),
    appendOperatorFeed: vi.fn(),
    openApprovalsPane: vi.fn(),
    ...overrides,
  };
}

function defaultFetch() {
  fetchMock.mockImplementation(() => Promise.resolve(mockResponse({})));
}

beforeEach(() => {
  fetchMock.mockClear();
  defaultFetch();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("useExtensionStudio", () => {
  it("builds studio entries from workflows, skills, MCP servers and extension packages", () => {
    const { result } = renderHook(() => useStudioWithEffects(makeInputs({
      workflows: [workflowInfo()],
      skills: [skillInfo({ extension_id: "pkg-1" })],
      mcpServers: [mcpServerInfo()],
      extensionPackages: [extensionPackageInfo()],
    })));

    expect(result.current.studioEntries.map((entry) => entry.id)).toEqual([
      "workflow:review-workflow",
      "skill:writer",
      "mcp:docs",
      "extension:pkg-1",
    ]);
    expect(result.current.studioEntries.map((entry) => entry.entityType)).toEqual([
      "workflow_definition",
      "skill",
      "mcp",
      "extension_manifest",
    ]);

    const skillEntry = result.current.studioEntries.find((entry) => entry.id === "skill:writer");
    expect(skillEntry?.packageReference).toBe("skills/writer.yaml");
    expect(skillEntry?.packageDisplayName).toBe("Research Pack");
    expect(skillEntry?.saveSupported).toBe(true);
    expect(skillEntry?.validationSupported).toBe(true);

    const manifestEntry = result.current.studioEntries.find((entry) => entry.id === "extension:pkg-1");
    expect(manifestEntry?.summary).toBe("Extension package manifest");
    expect(manifestEntry?.meta).toContain("workspace · reviewed · 1.0.0");
  });

  it("selects the first entry when the studio opens and repairs a stale selection", () => {
    const { result } = renderHook(() => useStudioWithEffects(makeInputs({
      workflows: [workflowInfo()],
      skills: [skillInfo()],
    })));

    act(() => {
      result.current.setStudioOpen(true);
    });
    expect(result.current.studioSelectedId).toBe("workflow:review-workflow");
    expect(result.current.selectedStudioEntry?.id).toBe("workflow:review-workflow");

    act(() => {
      result.current.setStudioSelectedId("stale:id");
    });
    expect(result.current.studioSelectedId).toBe("workflow:review-workflow");
  });

  it("loads the workflow source into the draft when an entry is selected", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/workflows/review-workflow/source")) {
        return Promise.resolve(mockResponse({ content: "steps: []", valid: true }));
      }
      return Promise.resolve(mockResponse({}));
    });
    const { result } = renderHook(() => useStudioWithEffects(makeInputs({ workflows: [workflowInfo()] })));

    await act(async () => {
      result.current.setStudioOpen(true);
    });
    expect(result.current.studioDraft).toBe("steps: []");
    expect(result.current.studioDraftValidation).toEqual({ content: "steps: []", valid: true });
  });

  it("validates a workflow draft and reports runtime readiness", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/workflows/validate")) return Promise.resolve(mockResponse({ valid: true }));
      if (url.includes("/api/capabilities/preflight")) {
        return Promise.resolve(mockResponse({ ready: true, blocking_reasons: [] }));
      }
      if (url.includes("/api/workflows/diagnostics")) {
        return Promise.resolve(mockResponse({ loaded_count: 1, error_count: 0, workflows: [], load_errors: [] }));
      }
      return Promise.resolve(mockResponse({}));
    });
    const { result } = renderHook(() => useStudioWithEffects(makeInputs({ workflows: [workflowInfo()] })));

    await act(async () => {
      result.current.setStudioOpen(true);
    });
    await act(async () => {
      await result.current.refreshStudioValidation();
    });
    expect(result.current.studioStatus).toBe("review-workflow is runtime-ready");
    expect(result.current.studioPreflight?.ready).toBe(true);
    expect(result.current.studioBusy).toBe(null);
  });

  it("saves a workflow draft, refreshes the cockpit and records success", async () => {
    const inputs = makeInputs({ workflows: [workflowInfo()] });
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/workflows/save")) return Promise.resolve(mockResponse({}));
      if (url.includes("/api/workflows/validate")) return Promise.resolve(mockResponse({ valid: true }));
      if (url.includes("/api/capabilities/preflight")) {
        return Promise.resolve(mockResponse({ ready: true, blocking_reasons: [] }));
      }
      if (url.includes("/api/workflows/diagnostics")) {
        return Promise.resolve(mockResponse({ loaded_count: 1, error_count: 0, workflows: [], load_errors: [] }));
      }
      return Promise.resolve(mockResponse({}));
    });
    const { result } = renderHook(() => useStudioWithEffects(inputs));

    await act(async () => {
      result.current.setStudioOpen(true);
    });
    await act(async () => {
      await result.current.saveStudioDraft();
    });
    expect(inputs.refreshCockpit).toHaveBeenCalled();
    expect(result.current.studioStatus).toBe("review-workflow saved");
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("review-workflow saved", "success");
  });

  it("routes approval-required lifecycle failures to the approvals pane", async () => {
    const inputs = makeInputs();
    const { result } = renderHook(() => useStudioWithEffects(inputs));

    let handled = false;
    await act(async () => {
      handled = await result.current.handleExtensionLifecycleFailure(
        {
          detail: {
            type: "approval_required",
            approval_id: "appr-1",
            tool_name: "install_extension",
            risk_level: "high",
            message: "Needs approval",
          },
        },
        "Failed to install",
        () => {},
      );
    });
    expect(handled).toBe(true);
    expect(inputs.openApprovalsPane).toHaveBeenCalledWith("appr-1");
    expect(inputs.appendOperatorFeed).toHaveBeenCalledWith("install_extension requires high approval", "info");
  });

  it("reports plain lifecycle failures without opening approvals", async () => {
    const inputs = makeInputs();
    const { result } = renderHook(() => useStudioWithEffects(inputs));
    const statuses: string[] = [];

    let handled = false;
    await act(async () => {
      handled = await result.current.handleExtensionLifecycleFailure(
        { detail: "disk full" },
        "Failed to install",
        (value) => statuses.push(value),
      );
    });
    expect(handled).toBe(false);
    expect(statuses).toEqual(["disk full"]);
    expect(inputs.openApprovalsPane).not.toHaveBeenCalled();

    await act(async () => {
      handled = await result.current.handleExtensionLifecycleFailure({}, "Failed to install", (value) => statuses.push(value));
    });
    expect(handled).toBe(false);
    expect(statuses).toEqual(["disk full", "Failed to install"]);
  });

  it("opens the studio for a matching entity and normalizes an unknown entity selection", () => {
    const { result } = renderHook(() => useStudioWithEffects(makeInputs({ workflows: [workflowInfo()] })));

    act(() => {
      result.current.openExtensionStudioForEntity({
        entityType: "workflow_definition",
        name: "review-workflow",
        meta: "",
        summary: "",
        details: {},
      });
    });
    expect(result.current.studioOpen).toBe(true);
    expect(result.current.studioSelectedId).toBe("workflow:review-workflow");

    act(() => {
      result.current.setStudioOpen(false);
    });
    act(() => {
      result.current.openExtensionStudioForEntity({
        entityType: "skill",
        name: "not-loaded-yet",
        meta: "",
        summary: "",
        details: {},
      });
    });
    expect(result.current.studioOpen).toBe(true);
    // The open-studio normalization effect repairs the synthetic selection to the
    // first loaded entry because no matching studio entry exists yet.
    expect(result.current.studioSelectedId).toBe("workflow:review-workflow");
  });

  it("marks packaged MCP entries read-only and says so on selection", async () => {
    const { result } = renderHook(() => useStudioWithEffects(makeInputs({
      mcpServers: [mcpServerInfo({ source: "extension", extension_id: "pkg-1", extension_reference: "mcp/docs.yaml" })],
      extensionPackages: [extensionPackageInfo()],
    })));

    await act(async () => {
      result.current.setStudioOpen(true);
      result.current.setStudioSelectedId("mcp:docs");
    });
    expect(result.current.selectedStudioEntry?.id).toBe("mcp:docs");
    expect(result.current.studioMcpReadOnly).toBe(true);
    expect(result.current.studioStatus).toBe(
      "Packaged MCP definitions are read-only here; use connector test/toggle controls or update the package itself.",
    );
    expect(result.current.selectedExtensionPackage?.id).toBe("pkg-1");
  });
});